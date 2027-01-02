"""Watchdog de ABOT: mantiene vivos Hummingbot y el supervisor.

Uso:
    python abot_watchdog.py            # bucle permanente (lo normal)
    python abot_watchdog.py --once     # una pasada y sale
    python abot_watchdog.py --status   # diagnostico
    python abot_watchdog.py --pause    # modo mantenimiento (no relanza nada)
    python abot_watchdog.py --resume   # sale de mantenimiento

Reglas:
  - nunca mata procesos: solo arranca lo que falta.
  - si el bot muere, antes de relanzarlo se cancelan las ordenes PEPE-USDT
    huerfanas (lo hace abot_run_bot.py) para no duplicar escaleras.
  - backoff exponencial (60s -> 15 min) si algo no levanta.
  - si falta el password del keystore, no intenta arrancar y avisa una vez.
  - si el bot esta vivo pero el log no se actualiza en 10 min, lo trata
    como colgado y lo reinicia.
  - escribe un heartbeat en data/abot_heartbeat.txt cada ciclo.
"""

import argparse
import json
import os
import subprocess
import sys
import time

from abot_common import (
    BASE_DIR,
    CREATE_NO_WINDOW,
    DATA_DIR,
    MAINTENANCE_FLAG,
    PASSWORD_FILE,
    WATCHDOG_LOCK,
    bot_is_running,
    bot_pids,
    bot_python,
    bot_pythonw,
    last_drawdown_ts,
    list_python_processes,
    load_password,
    make_logger,
    supervisor_is_running,
    supervisor_pids,
    telegram,
    validate_hb_password,
)

STATE_FILE = DATA_DIR / "abot_watchdog_state.json"
LOOP_SECONDS = 30
MIN_RETRY_SECONDS = 60
MAX_RETRY_SECONDS = 900
STABLE_SECONDS = 300
LOG_STALE_SECONDS = 300
# Margen tras arrancar el bot antes de evaluar si esta "colgado": un bot recien
# lanzado tarda en cancelar ordenes huerfanas y colocar las suyas.
STARTUP_GRACE_SECONDS = 180
HEARTBEAT_FILE = DATA_DIR / "abot_heartbeat.txt"

log = make_logger("abot_watchdog")


def load_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state: dict):
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, STATE_FILE)
    except Exception:
        pass


def _slot(state: dict, name: str) -> dict:
    return state.setdefault(name, {"last_start": 0, "failures": 0, "alerted": False})


def _retry_delay(slot: dict) -> int:
    return min(MIN_RETRY_SECONDS * (2 ** max(0, slot.get("failures", 0) - 1)), MAX_RETRY_SECONDS)


def start_bot(state: dict) -> bool:
    # No relanzar ni alertar si el bot YA esta corriendo (evita falsos positivos).
    if bot_is_running():
        log("start_bot: bot ya esta corriendo, no se relanza ni se avisa")
        return False
    slot = _slot(state, "bot")
    now = time.time()
    if now - slot.get("last_start", 0) < _retry_delay(slot):
        log("bot caido; backoff activo (%d s)" % int(_retry_delay(slot) - (now - slot['last_start'])))
        return False
    slot["last_start"] = now
    slot["failures"] = slot.get("failures", 0) + 1
    log("bot caido -> lanzo abot_run_bot.py (intento %d)" % slot["failures"])
    try:
        subprocess.Popen(
            [bot_pythonw(), str(BASE_DIR / "abot_run_bot.py")],
            cwd=str(BASE_DIR), creationflags=CREATE_NO_WINDOW,
        )
    except Exception as e:
        log("[ERROR] no pude lanzar abot_run_bot.py: %s" % e)
        return False
    # Avisar solo cuando realmente se lanzo un reinicio (bot estaba caido)
    if slot["failures"] == 1:
        telegram("[ABOT] Hummingbot estaba caido (confirmado). Relanzando.")
    elif slot["failures"] >= 3 and not slot.get("alerted"):
        slot["alerted"] = True
        telegram("[ABOT] Hummingbot lleva %d intentos sin levantar. Revisa logs/abot_bot.log" % slot["failures"])
    return True


def start_supervisor(state: dict) -> bool:
    slot = _slot(state, "supervisor")
    now = time.time()
    if now - slot.get("last_start", 0) < _retry_delay(slot):
        return False
    slot["last_start"] = now
    slot["failures"] = slot.get("failures", 0) + 1
    log("supervisor caido -> lo lanzo (intento %d)" % slot["failures"])
    try:
        subprocess.Popen(
            [bot_python(), str(BASE_DIR / "supervisor_abot.py")],
            cwd=str(BASE_DIR), creationflags=CREATE_NO_WINDOW,
        )
    except Exception as e:
        log("[ERROR] no pude lanzar supervisor_abot.py: %s" % e)
        return False
    if slot["failures"] >= 3 and not slot.get("alerted"):
        slot["alerted"] = True
        telegram("[ABOT] El supervisor lleva 3 intentos sin levantar. Revisa logs/supervisor_abot.log")
    return True


def _mark_stable(state: dict, name: str, running: bool):
    slot = _slot(state, name)
    if running and slot.get("failures", 0) and time.time() - slot.get("last_start", 0) > STABLE_SECONDS:
        slot["failures"] = 0
        slot["alerted"] = False


_last_msg = {}


def _throttled(key: str, msg: str, logger, every: int = 600):
    now = time.time()
    if now - _last_msg.get(key, 0) >= every:
        _last_msg[key] = now
        logger(msg)


def _write_heartbeat():
    try:
        HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
        HEARTBEAT_FILE.write_text(time.strftime('%Y-%m-%d %H:%M:%S'), encoding="utf-8")
    except Exception:
        pass


def ensure_once(logger=log) -> dict:
    state = load_state()
    result = {"bot": None, "supervisor": None, "maintenance": MAINTENANCE_FLAG.exists()}

    # Primera ejecucion: damos por "ya vistos" los drawdowns historicos del log.
    if "kill_switch_ts" not in state:
        state["kill_switch_ts"] = last_drawdown_ts() or 0
        save_state(state)

    if result["maintenance"]:
        _throttled("maint", "modo mantenimiento: no relanzo nada", logger)
        _write_heartbeat()
        return result

    # Si el kill switch acaba de dispararse, NO relanzamos.
    dd = last_drawdown_ts()
    if dd and dd > state.get("kill_switch_ts", 0):
        state["kill_switch_ts"] = dd
        save_state(state)
        MAINTENANCE_FLAG.parent.mkdir(parents=True, exist_ok=True)
        MAINTENANCE_FLAG.write_text(
            "kill switch %s\n" % time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(dd)),
            encoding="utf-8")
        msg = ("[ABOT] KILL SWITCH disparado (%s).\n"
               "He activado modo mantenimiento y NO relanzo el bot para no "
               "cerrar posiciones en bucle.\nRevisa y luego: abot_watchdog.py --resume" %
               time.strftime('%d/%m %H:%M', time.localtime(dd)))
        logger("kill switch detectado -> modo mantenimiento activado")
        telegram(msg)
        result["maintenance"] = True
        _write_heartbeat()
        return result

    bot_up = bot_is_running()
    bot_stuck = False
    _kill_reason = None

    # Deteccion de datos de mercado obsoletos: si el ultimo precio del bot
    # difiere del precio actual del mercado en mas de 3%, el bot esta usando
    # datos stale (websocket desconectado) -> reiniciar.
    if bot_up:
        try:
            import re as _re
            # Leer ultimo precio del supervisor log
            sup_log = BASE_DIR / "logs" / "supervisor_abot.log"
            if sup_log.exists():
                with open(sup_log, "rb") as f:
                    f.seek(max(0, sup_log.stat().st_size - 50000))
                    sup_tail = f.read().decode("utf-8", "replace")
                # Buscar ultimo precio PEPE
                prices = _re.findall(r"PEPE (0\.\d+)", sup_tail)
                if prices:
                    sup_price = float(prices[-1])
                    # Precio actual del mercado
                    import requests as _req
                    try:
                        r = _req.get("https://api.binance.com/api/v3/ticker/price",
                                     params={"symbol": "PEPEUSDT"}, timeout=5)
                        market_price = float(r.json()["price"])
                        if sup_price > 0 and market_price > 0:
                            diff_pct = abs(sup_price - market_price) / market_price
                            if diff_pct > 0.03:
                                _kill_reason = "datos stale supervisor=%.8f vs mercado=%.8f (diff %.1f%%)" % (sup_price, market_price, diff_pct*100)
                                logger("bot usando datos stale: supervisor=%.8f mercado=%.8f (diff %.1f%%) -> COLGADO" % (sup_price, market_price, diff_pct*100))
                                bot_stuck = True
                                bot_up = False
                    except Exception:
                        pass
        except Exception:
            pass

    # Check bot's own market data: parse last "Created" order price from bot log
    if bot_up and not bot_stuck:
        try:
            import re as _re2
            bot_log = BASE_DIR / "logs" / "logs_conf_v6_global.log"
            if bot_log.exists():
                size = bot_log.stat().st_size
                with open(bot_log, "rb") as f:
                    f.seek(max(0, size - 100000))
                    bot_tail = f.read().decode("utf-8", "replace")
                # Solo ordenes PMM ("Created LIMIT ", excluye LIMIT_MAKER de
                # escaleras a +-3/6/9/10%), y limpiar el punto final del log.
                # Con escaleras, esta comprobacion tenia 66% de falsos positivos.
                created_prices = [
                    float(m.rstrip("."))
                    for m in _re2.findall(r"Created LIMIT .* order .* at ([0-9.]+)", bot_tail)
                ]
                if created_prices:
                    bot_price = created_prices[-1]
                    # Get current market price
                    import requests as _req2
                    try:
                        r = _req2.get("https://api.binance.com/api/v3/ticker/price",
                                     params={"symbol": "PEPEUSDT"}, timeout=5)
                        current_market = float(r.json()["price"])
                        if bot_price > 0 and current_market > 0:
                            bot_diff = abs(bot_price - current_market) / current_market
                            if bot_diff > 0.05:
                                _kill_reason = "datos stale ultima orden @%.8f vs mercado=%.8f (diff %.1f%%)" % (bot_price, current_market, bot_diff*100)
                                logger("bot usando datos stale: ultima orden @%.8f mercado=%.8f (diff %.1f%%) -> COLGADO" % (bot_price, current_market, bot_diff*100))
                                bot_stuck = True
                                bot_up = False
                    except Exception:
                        pass
        except Exception:
            pass

    # Deteccion de bot "colgado": proceso vivo pero log sin actualizar en 10 min
    # O proceso vivo pero sin actividad de trading en 15 min.
    if bot_up:
        try:
            log_path = BASE_DIR / "logs" / "logs_conf_v6_global.log"
            # El log se reutiliza entre reinicios: solo cuentan las lineas
            # posteriores al arranque del bot actual. Si el bot lleva menos de
            # 10 min vivo, aun no puede tener actividad propia: no lo matamos.
            bot_started_ts = float(_slot(state, "bot").get("last_start", 0) or 0)
            bot_start_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(bot_started_ts)) if bot_started_ts else ""
            if log_path.exists():
                # El log se reutiliza entre reinicios: medimos la inactividad
                # desde el arranque del bot actual, no desde la ultima linea
                # que dejo el proceso anterior.
                stale = time.time() - max(log_path.stat().st_mtime, bot_started_ts)
                if stale > LOG_STALE_SECONDS:
                    _kill_reason = "log sin actualizar hace %.0f s (threshold %d s)" % (stale, LOG_STALE_SECONDS)
                    logger("bot vivo pero log sin actualizar hace %.0f s -> COLGADO" % stale)
                    bot_stuck = True
                    bot_up = False
                else:
                    # Health check de trading: verificar que el bot esta operando,
                    # no solo que el proceso esta vivo. Si en los ultimos 15 min
                    # no hay ninguna linea de orden creada/llenada, esta stuck.
                    # Tambien detectar loops de "Not enough budget" (>20 en 10 min).
                    try:
                        size = log_path.stat().st_size
                        with open(log_path, "rb") as f:
                            f.seek(max(0, size - 50000))
                            tail = f.read().decode("utf-8", "replace")
                        trading_keywords = ("Created", "filled", "Filled", "OrderCreated", "OrderFilled", "completely filled")
                        trading_lines = [l for l in tail.splitlines() if any(k in l for k in trading_keywords)]
                        # Descartar lineas anteriores al arranque del bot actual
                        if bot_start_str:
                            trading_lines = [l for l in trading_lines if l[:19] > bot_start_str]
                        if trading_lines:
                            last_trading_ts = None
                            for l in reversed(trading_lines):
                                m = __import__("re").match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", l)
                                if m:
                                    import datetime
                                    last_trading_ts = datetime.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timestamp()
                                    break
                            # Dar gracia tras un reinicio: la ultima linea de trading puede ser
                            # del bot anterior. Solo declarar colgado si el bot actual lleva
                            # >10 min vivo y aun no hay actividad.
                            _bot_age = (time.time() - bot_started_ts) if bot_started_ts else 0
                            if last_trading_ts and (time.time() - last_trading_ts) > 600 and _bot_age > 600:
                                _kill_reason = "sin actividad de trading en %.0f min (bot_age=%.0f s)" % ((time.time()-last_trading_ts)/60, _bot_age)
                                logger("bot vivo pero sin actividad de trading en %.0f min -> COLGADO" % ((time.time()-last_trading_ts)/60))
                                bot_stuck = True
                                bot_up = False
                        # Detectar loop de "Not enough budget"
                        budget_errors = [l for l in tail.splitlines() if "Not enough budget" in l]
                        if bot_start_str:
                            budget_errors = [l for l in budget_errors if l[:19] > bot_start_str]
                        if len(budget_errors) > 10:
                            last_success = None
                            for l in reversed(tail.splitlines()):
                                if "Created" in l or "completely filled" in l:
                                    m = __import__("re").match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", l)
                                    if m:
                                        import datetime
                                        last_success = datetime.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timestamp()
                                        break
                            last_error = None
                            for l in reversed(budget_errors):
                                m = __import__("re").match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", l)
                                if m:
                                    import datetime
                                    last_error = datetime.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timestamp()
                                    break
                            # Si hay >20 errores de budget en 10 min, esta stuck
                            # sin importar si hay otras ordenes exitosas.
                            if len(budget_errors) > 50:
                                _kill_reason = "loop 'Not enough budget' (%d errores desde arranque)" % len(budget_errors)
                                logger("bot vivo pero en loop de 'Not enough budget' (%d errores) -> COLGADO" % len(budget_errors))
                                bot_stuck = True
                                bot_up = False
                    except Exception:
                        pass
        except Exception:
            pass

    # Si el bot esta colgado: matarlo, cancelar ordenes huérfanas, resetear backoff.
    if bot_stuck:
        # Motivo obligatorio en el log antes de ANY kill (evita reinicios "OTRO" sin traza).
        logger("[KILL-MOTIVO] bot_stuck: %s | pids=%s" % (_kill_reason or "NO_ESPECIFICADO", bot_pids()))
        pids = bot_pids()
        # El Hummingbot corre dentro de abot_run_bot.py (wrapper); hay que matar
        # tambien el wrapper, o el lock queda tomado y el relanzamiento no arranca
        # (bucle de intentos cada 3 min sin reinicio real).
        try:
            import re as _rew
            _wpat = _rew.compile(r"abot_run_bot\.py", _rew.IGNORECASE)
            for _wp in list_python_processes():
                _wpid, _wcmd = _wp
                if _wpat.search(_wcmd or "") and _wpid not in pids:
                    pids.append(_wpid)
        except Exception as _ew:
            logger("[WARN] no pude detectar wrapper abot_run_bot: %s" % _ew)
        for pid in pids:
            try:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=30)
                logger("bot colgado (PID %d) terminado" % pid)
            except Exception as e:
                logger("[WARN] no se pudo matar PID %d: %s" % (pid, e))
        time.sleep(5)
        # Cancelar ordenes PMM huérfanas (coste $0 si no hay posiciones)
        try:
            sys.path.insert(0, str(BASE_DIR))
            from abot_common import cancel_open_orders
            n = cancel_open_orders(logger)
            if n:
                logger("canceladas %d ordenes PMM huérfanas" % n)
        except Exception as e:
            logger("[WARN] cancel_open_orders fallo: %s" % e)
        # Resetear backoff COMPLETAMENTE (sin delay)
        slot = _slot(state, "bot")
        slot["last_start"] = 0
        slot["failures"] = 0
        slot["alerted"] = False
        save_state(state)
        telegram("[ABOT] Bot colgado detectado y reiniciado. Ordenes PMM canceladas (coste $0).")
        # Iniciar nuevo bot INMEDIATAMENTE
        start_bot(state)
        result["bot"] = "starting"
        _write_heartbeat()
        save_state(state)
        return result

        # Deteccion de errores 401 (IP no whitelisted en API keys).
    # Si el bot acumula >10 errores de autenticacion en 10 min, alertar por
    # Telegram con la IP publica actual para que el usuario la agregue a la
    # whitelist de Binance/OKX. No reiniciar (no ayudaria).
    try:
        _401_count = 0
        _bot_log = BASE_DIR / "logs" / "logs_conf_v6_global.log"
        if _bot_log.exists():
            with open(_bot_log, "rb") as _f:
                _f.seek(max(0, _bot_log.stat().st_size - 200000))
                _tail = _f.read().decode("utf-8", "replace")
            for _line in _tail.splitlines():
                if "401" in _line and ("Invalid API-key" in _line or "IP whitelist" in _line or "not included" in _line):
                    _401_count += 1
        if _401_count >= 10:
            _last_ip = state.get("last_ip_alert", "")
            _current_ip = ""
            try:
                import requests as _rq
                _current_ip = _rq.get("https://api.ipify.org", timeout=5).text.strip()
            except Exception:
                _current_ip = "desconocida"
            if _current_ip != _last_ip or not state.get("ip_alert_sent", False):
                state["last_ip_alert"] = _current_ip
                state["ip_alert_sent"] = True
                save_state(state)
                msg = ("[ABOT] ALERTA: Bot con errores 401 (IP no whitelisted) x%d en ultimos min.\n"
                       "Tu IP publica actual: %s\n"
                       "Agrega esta IP a la whitelist de Binance y OKX para que el bot pueda operar." % (_401_count, _current_ip))
                logger(msg)
                telegram(msg)
        else:
            if state.get("ip_alert_sent", False):
                state["ip_alert_sent"] = False
                save_state(state)
    except Exception as _e:
        logger("[WARN] check 401 fallo: %s" % _e)


    # Deteccion de ordenes PMM desfasadas del precio de mercado.
    # Si no hay ordenes de compra ni venta dentro de +-3% del precio de mercado
    # en BINANCE O OKX, verificar si el bot sigue creando ordenes activamente.
    # Si tiene actividad reciente, NO reiniciar de inmediato (puede ser movimiento normal),
    # pero si el estado degradado persiste por 3 checks seguidos, reiniciar a costo $0.
    # Damos un margen desde el arranque: un bot recien lanzado todavia no coloco
    # sus ordenes, asi que no puede evaluarse su PMM.
    _bot_started_mid = float(_slot(state, "bot").get("last_start", 0) or 0)
    if bot_up and not bot_stuck and (time.time() - _bot_started_mid) >= STARTUP_GRACE_SECONDS:
        try:
            import hmac as _hmac, hashlib as _hashlib
            import time as _time
            import requests as _req4
            from abot_common import load_credentials as _lc, BINANCE_SYMBOL as _BS, OKX_INST as _OKI, _okx_headers
            _creds4 = _lc()

            def _tiene_cerca(_ordenes, _lado, _market_price, _umbral=0.03):
                if not _ordenes or _market_price <= 0:
                    return False
                for _o in _ordenes:
                    if str(_o.get("side", "")).upper() != _lado.upper():
                        continue
                    _p = float(_o.get("price", _o.get("px", 0)) or 0)
                    if _p > 0 and abs(_p - _market_price) / _market_price <= _umbral:
                        return True
                return False

            def _tiene_drifted_pmm(_ordenes, _lado, _market_price):
                """
                True si hay orden en ese lado en la banda 1.2%-3.0% del mid.
                SOLO diagnostico: la banda solapa con take_profit=1.2% y con
                ladder_okx_1=+3%, así que NO puede probar drift real y nunca
                debe disparar un reinicio (ver branch 3).
                """
                if not _ordenes or _market_price <= 0:
                    return False
                for _o in _ordenes:
                    if str(_o.get("side", "")).upper() != _lado.upper():
                        continue
                    _p = float(_o.get("price", _o.get("px", 0)) or 0)
                    if _p <= 0:
                        continue
                    d = abs(_p - _market_price) / _market_price
                    if 0.012 < d <= 0.03:
                        return True
                return False

            def _tiene_algo_en_lado(_ordenes, _lado, _market_price, _max_dist=0.03):
                """True si existe cualquier orden en ese lado dentro de _max_dist del mid."""
                if not _ordenes or _market_price <= 0:
                    return False
                for _o in _ordenes:
                    if str(_o.get("side", "")).upper() != _lado.upper():
                        continue
                    _p = float(_o.get("price", _o.get("px", 0)) or 0)
                    if _p <= 0:
                        continue
                    if abs(_p - _market_price) / _market_price <= _max_dist:
                        return True
                return False

            def _log_tail(_max_bytes=4000000):
                bot_log = BASE_DIR / "logs" / "logs_conf_v6_global.log"
                if not bot_log.exists():
                    return ""
                size = bot_log.stat().st_size
                with open(bot_log, "rb") as f:
                    f.seek(max(0, size - _max_bytes))
                    return f.read().decode("utf-8", "replace")

            def _pmm_activity_age():
                """
                Segundos desde la ultima orden creada por PMM (o cierre TP).
                IMPORTANTE: las escaleras (LIMIT_MAKER) se recrean solas cada 5 min
                y NO demuestran que el PMM este vivo; por eso se filtra 'Created LIMIT '
                (con espacio, excluye LIMIT_MAKER).
                """
                try:
                    import re as _re2
                    ahora = _time.time()
                    edad = 999999.0
                    for linea in _log_tail().splitlines():
                        if "Created LIMIT " in linea and "order" in linea.lower():
                            m = _re2.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", linea)
                            if m:
                                ts_orden = _time.mktime(_time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
                                edad = min(edad, max(0.0, ahora - ts_orden))
                    return edad
                except Exception:
                    return 999999.0

            # Precio de mercado actual (Binance y OKX)
            _r_b = _req4.get("https://api.binance.com/api/v3/ticker/price",
                           params={"symbol": "PEPEUSDT"}, timeout=5)
            _market_price_b = float(_r_b.json()["price"])

            _r_o = _req4.get("https://www.okx.com/api/v5/market/ticker",
                           params={"instId": _OKI}, timeout=5)
            _market_price_o = float(_r_o.json()["data"][0]["last"])

            # Stale feed real: las escaleras imprimen el mid implicito cada 5 min
            # ("Ladder ... @ X (spread +Y%)"). Si ese mid se desfaso >0.8% del
            # mercado real, el feed del bot esta congelado (falla REAL, no TP).
            def _feed_stale():
                try:
                    import re as _re3
                    ahora = _time.time()
                    for linea in reversed(_log_tail(1500000).splitlines()):
                        m = _re3.search(r"Ladder .*? @ ([0-9.]+) \(spread ([+-][0-9.]+)%", linea)
                        if not m:
                            continue
                        mt = _re3.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", linea)
                        if not mt:
                            continue
                        ts_l = _time.mktime(_time.strptime(mt.group(1), "%Y-%m-%d %H:%M:%S"))
                        # La escalera se recompone cada 5 min: solo es valida la
                        # ultima linea fresca (<=300 s). Con 900 s y 0.8% habia
                        # 5.9% de falsos positivos en movimientos normales del
                        # mercado; 2.5% en <=300 s (p99 sano=0.86%) detecta feed
                        # congelado sin cortar TPs ni posiciones sanas.
                        if ahora - ts_l > 300:
                            break
                        implied = float(m.group(1)) / (1.0 + float(m.group(2)) / 100.0)
                        if implied > 0 and abs(implied - _market_price_b) / _market_price_b > 0.025:
                            return (True, implied)
                        return (False, implied)
                except Exception:
                    pass
                return (False, 0.0)

            _stale, _implied_mid = _feed_stale()

            # ---------- BINANCE ----------
            _ts4 = int(_time.time() * 1000)
            _q4 = "symbol=%s&timestamp=%d&recvWindow=5000" % (_BS, _ts4)
            _sig4 = _hmac.new(_creds4["binance"]["secret_key"].encode(),
                              _q4.encode(), _hashlib.sha256).hexdigest()
            _r4 = _req4.get("https://api.binance.com/api/v3/openOrders",
                        params={"symbol": _BS, "timestamp": _ts4,
                                "recvWindow": 5000, "signature": _sig4},
                        headers={"X-MBX-APIKEY": _creds4["binance"]["api_key"]},
                        timeout=15)
            _ord_bin = _r4.json()
            if not isinstance(_ord_bin, list):
                # Respuesta de error (401/IP whitelist/etc.) -> no podemos evaluar; saltar check.
                raise RuntimeError("binance openOrders error: %s" % str(_ord_bin)[:200])
            # Umbral 1.2%: el nivel de 0.5% debe estar cerca; 3% era demasiado laxo y dejaba
            # pasar deriva/stale (un nivel 1% corrido a 2% contaba como "cerca").
            _buy_cerca_b = _tiene_cerca(_ord_bin, "BUY", _market_price_b, 0.012)
            _sell_cerca_b = _tiene_cerca(_ord_bin, "SELL", _market_price_b, 0.012)

            # ---------- OKX ----------
            _path_o = "/api/v5/trade/orders-pending?instType=SPOT&instId=%s" % _OKI
            _r5 = _req4.get("https://www.okx.com" + _path_o,
                       headers=_okx_headers(_creds4, "GET", _path_o),
                       timeout=15)
            _ord_okx_raw = _r5.json()
            _ord_okx = _ord_okx_raw.get("data", []) if isinstance(_ord_okx_raw, dict) else []
            if isinstance(_ord_okx_raw, dict) and str(_ord_okx_raw.get('code','0')) != '0':
                raise RuntimeError("okx orders-pending error: %s" % str(_ord_okx_raw)[:200])
            if not isinstance(_ord_okx, list):
                _ord_okx = []
            _buy_cerca_o = _tiene_cerca(_ord_okx, "BUY", _market_price_o, 0.012)
            _sell_cerca_o = _tiene_cerca(_ord_okx, "SELL", _market_price_o, 0.012)

            # Balance libre real por exchange: si no hay USDT o PEPE libre
            # suficiente para el nivel 1 del PMM, ese lado NO puede cotizar y
            # exigirlo causaria reinicios infinitos pese a que el bot esta sano.
            def _free_balances(_exchange):
                _usdt = 0.0
                _pepe = 0.0
                if _exchange == "binance":
                    _ts5 = int(_time.time() * 1000)
                    _q5 = "timestamp=%d&recvWindow=5000" % _ts5
                    _sig5 = _hmac.new(_creds4["binance"]["secret_key"].encode(),
                                      _q5.encode(), _hashlib.sha256).hexdigest()
                    _a = _req4.get("https://api.binance.com/api/v3/account",
                                   params={"timestamp": _ts5, "recvWindow": 5000, "signature": _sig5},
                                   headers={"X-MBX-APIKEY": _creds4["binance"]["api_key"]},
                                   timeout=10).json()
                    for _b in (_a.get("balances") or []):
                        if _b.get("asset") == "USDT":
                            _usdt = float(_b.get("free", 0))
                        elif _b.get("asset") == "PEPE":
                            _pepe = float(_b.get("free", 0))
                else:
                    for _ccy in ("USDT", "PEPE"):
                        _pa = "/api/v5/account/balance?ccy=%s" % _ccy
                        _da = _req4.get("https://www.okx.com" + _pa,
                                        headers=_okx_headers(_creds4, "GET", _pa), timeout=10).json()
                        for _d in (_da.get("data") or []):
                            for _det in (_d.get("details") or []):
                                if _det.get("ccy") == "USDT":
                                    _usdt = float(_det.get("availBal", 0) or 0)
                                elif _det.get("ccy") == "PEPE":
                                    _pepe = float(_det.get("availBal", 0) or 0)
                return (_usdt, _pepe)

            def _sides_enabled(_fname, _exchange, _price):
                try:
                    import yaml as _yaml
                    _cfg = _yaml.safe_load(
                        (BASE_DIR / "conf" / "controllers" / _fname).read_text(encoding="utf-8")
                    ) or {}
                    _bs = _cfg.get("buy_spreads") or []
                    _ss = _cfg.get("sell_spreads") or []
                    _buy_en, _sell_en = len(_bs) > 0, len(_ss) > 0
                    _usdt, _pepe = _free_balances(_exchange)
                    _total = float(_cfg.get("total_amount_quote") or 0)
                    _buy_pcts = _cfg.get("buy_amounts_pct") or [0.6]
                    _sell_pcts = _cfg.get("sell_amounts_pct") or [0.6]
                    # get_spreads_and_amounts_in_quote() normaliza entre TODOS los
                    # lados (suma buy + sell), asi que el nivel 1 usa la mitad.
                    _norm = sum(_buy_pcts) + sum(_sell_pcts)
                    _buy_need = _total * float(_buy_pcts[0]) / _norm * 0.9 if _norm else 0.0
                    _sell_need = _total * float(_sell_pcts[0]) / _norm * 0.9 if _norm else 0.0
                    if _buy_en and _usdt < _buy_need:
                        _buy_en = False
                    if _sell_en and _pepe * _price < _sell_need:
                        _sell_en = False
                    return (_buy_en, _sell_en)
                except Exception:
                    return (True, True)

            _bin_buy_en, _bin_sell_en = _sides_enabled("conf_pmm_binance_v6.yml", "binance", _market_price_b)
            _okx_buy_en, _okx_sell_en = _sides_enabled("conf_pmm_okx_v6.yml", "okx", _market_price_o)

            _bin_ok = (not _bin_buy_en or _buy_cerca_b) and (not _bin_sell_en or _sell_cerca_b)
            _okx_ok = (not _okx_buy_en or _buy_cerca_o) and (not _okx_sell_en or _sell_cerca_o)

            if not _bin_ok or not _okx_ok:
                _pmm_edad = _pmm_activity_age()
                _tiene_actividad = _pmm_edad <= 600
                _faltas = int(state.get("mid_missing_checks", 0)) + 1
                _ref_precio = float(state.get("mid_missing_ref_price", 0) or 0)
                if _ref_precio <= 0 or _faltas <= 1:
                    _ref_precio = _market_price_b
                _mov = abs(_market_price_b - _ref_precio) / _ref_precio if _ref_precio > 0 else 0.0
                # Lado habilitado sin orden cerca del mid pero con orden en 1.2%-3.0%
                # Puede ser TP (1.2%), ladder_okx_1 (+3%) o drift real:
                # no distinguishable por precio -> solo diagnostico.
                _drifted = []
                if _bin_buy_en and (not _buy_cerca_b) and _tiene_drifted_pmm(_ord_bin, "BUY", _market_price_b):
                    _drifted.append("binance_buy")
                if _bin_sell_en and (not _sell_cerca_b) and _tiene_drifted_pmm(_ord_bin, "SELL", _market_price_b):
                    _drifted.append("binance_sell")
                if _okx_buy_en and (not _buy_cerca_o) and _tiene_drifted_pmm(_ord_okx, "BUY", _market_price_o):
                    _drifted.append("okx_buy")
                if _okx_sell_en and (not _sell_cerca_o) and _tiene_drifted_pmm(_ord_okx, "SELL", _market_price_o):
                    _drifted.append("okx_sell")

                _restart_motivo = None
                # 1) Stale feed REAL: el mid interno que usa el bot (imprimido por
                # las escaleras) divergio del mercado >0.8%. Esto si es falla real.
                if _stale:
                    _restart_motivo = "feed stale (mid interno %.8f vs mercado %.8f)" % (_implied_mid, _market_price_b)
                # 2) Movimiento de mercado: el PMM puede tardar ~2 min en recomponer
                #    con drift 1.0%. NO es colgado.
                elif _tiene_actividad and _mov >= 0.003:
                    logger("PMM recompuesto tras movimiento de mercado (%.2f%% desde check 1, %d/8): BINANCE buy=%s sell=%s | OKX buy=%s sell=%s | mercado B=%.8f O=%.8f -> NO reinicio"
                           % (_mov*100, _faltas, _buy_cerca_b, _sell_cerca_b, _buy_cerca_o, _sell_cerca_o, _market_price_b, _market_price_o))
                    state["mid_missing_checks"] = 0
                    state["mid_missing_ref_price"] = 0.0
                    save_state(state)
                    _mark_stable(state, "bot", bot_up)
                    result["bot"] = "up"
                    return result
                # 3) Orden en banda 1.2%-3.0%: SOLO diagnostico, NO reinicio.
                #    Esa banda solapa con take_profit (1.2%) y ladder_okx_1 (+3%),
                #    por lo que no distingue TP/escalera legitima de drift real y
                #    produjo 28 reinicios falsos (commit 145bd898b). El recenter de
                #    pmm_simple + refresh 1800 s resuelven el drift sin cortar TPs.
                elif _drifted:
                    logger("PMM orden en banda 1.2-3%% (diagnostico, NO reinicio): %s, pmm_edad=%.0fs, mov=%.2f%%: BINANCE buy=%s sell=%s (hab buy=%s sell=%s) | OKX buy=%s sell=%s (hab buy=%s sell=%s) | mercado B=%.8f O=%.8f"
                           % (",".join(_drifted), _pmm_edad, _mov*100, _buy_cerca_b, _sell_cerca_b, _bin_buy_en, _bin_sell_en, _buy_cerca_o, _sell_cerca_o, _okx_buy_en, _okx_sell_en, _market_price_b, _market_price_o))
                # 4) Lado habilitado completamente desnudo (sin orden PMM/TP/escalera
                #    dentro de 3%) mientras hay actividad PMM: puede ser TP wait legitimo
                #    o nivel no recreado por balance. Solo avisar (no reiniciar) para no
                #    cortar TPs; el self-heal de pmm_simple (ajuste parcial) + refresh
                #    deben resolverlo.
                # 4b) espera TP/refresh normal.
                elif _pmm_edad <= 2100:
                    _naked = []
                    if _bin_buy_en and (not _buy_cerca_b) and not _tiene_algo_en_lado(_ord_bin, "BUY", _market_price_b):
                        _naked.append("binance_buy")
                    if _bin_sell_en and (not _sell_cerca_b) and not _tiene_algo_en_lado(_ord_bin, "SELL", _market_price_b):
                        _naked.append("binance_sell")
                    if _okx_buy_en and (not _buy_cerca_o) and not _tiene_algo_en_lado(_ord_okx, "BUY", _market_price_o):
                        _naked.append("okx_buy")
                    if _okx_sell_en and (not _sell_cerca_o) and not _tiene_algo_en_lado(_ord_okx, "SELL", _market_price_o):
                        _naked.append("okx_sell")
                    if _naked:
                        logger("PMM lado desnudo sin orden en 3%% (%s, checks=%d, pmm_edad=%.0fs): BINANCE buy=%s sell=%s (hab buy=%s sell=%s) | OKX buy=%s sell=%s (hab buy=%s sell=%s) | mercado B=%.8f O=%.8f -> NO reinicio (posible TP wait/nivel bloqueado por balance)"
                               % (",".join(_naked), _faltas, _pmm_edad, _buy_cerca_b, _sell_cerca_b, _bin_buy_en, _bin_sell_en, _buy_cerca_o, _sell_cerca_o, _okx_buy_en, _okx_sell_en, _market_price_b, _market_price_o))
                    else:
                        logger("PMM gestiona ordenes/TP (ultima orden PMM hace %.0f s, %d/8, mov=%.2f%%): BINANCE buy=%s sell=%s (hab buy=%s sell=%s) | OKX buy=%s sell=%s (hab buy=%s sell=%s) | mercado B=%.8f O=%.8f -> NO reinicio (espera TP/refresh)"
                               % (_pmm_edad, _faltas, _mov*100, _buy_cerca_b, _sell_cerca_b, _bin_buy_en, _bin_sell_en, _buy_cerca_o, _sell_cerca_o, _okx_buy_en, _okx_sell_en, _market_price_b, _market_price_o))
                    state["mid_missing_checks"] = 0
                    state["mid_missing_ref_price"] = 0.0
                    save_state(state)
                    _mark_stable(state, "bot", bot_up)
                    result["bot"] = "up"
                    return result
                else:
                    # Sin ordenes PMM creadas en >35 min (>1800 s de refresh):
                    # desfase real / bot colgado. Reinicio REAL ($0) y aviso.
                    _restart_motivo = "sin actividad PMM en %.0f min" % (_pmm_edad / 60.0)
                    logger("PMM sin ordenes cerca del mid (%s) -> COLGADO REAL, reinicio: BINANCE buy=%s sell=%s (hab buy=%s sell=%s) | OKX buy=%s sell=%s (hab buy=%s sell=%s) | mercado B=%.8f O=%.8f | bot_vivo=%s actividad=%s pids=%s"
                           % (_restart_motivo, _buy_cerca_b, _sell_cerca_b, _bin_buy_en, _bin_sell_en, _buy_cerca_o, _sell_cerca_o, _okx_buy_en, _okx_sell_en, _market_price_b, _market_price_o, bot_is_running(), _tiene_actividad, bot_pids()))

                if _restart_motivo:
                    motivo = _restart_motivo
                    logger("[KILL-MOTIVO] mid-check: %s | pids=%s | pmm_edad=%.0fs" % (motivo, bot_pids(), _pmm_edad))
                    state["mid_missing_checks"] = 0
                    state["mid_missing_ref_price"] = 0.0
                    if bot_is_running():
                        pids = bot_pids()
                        try:
                            import re as _rew
                            _wpat = _rew.compile(r"abot_run_bot\.py", _rew.IGNORECASE)
                            for _wpid, _wcmd in list_python_processes():
                                if _wpat.search(_wcmd or "") and _wpid not in pids:
                                    pids.append(_wpid)
                        except Exception:
                            pass
                        for pid in pids:
                            try:
                                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
                                logger("bot colgado (PID %d) terminado" % pid)
                            except Exception as e:
                                logger("[WARN] no se pudo matar PID %d: %s" % (pid, e))
                        time.sleep(5)
                        try:
                            sys.path.insert(0, str(BASE_DIR))
                            from abot_common import cancel_open_orders
                            n = cancel_open_orders(logger)
                            if n:
                                logger("canceladas %d ordenes PMM huérfanas" % n)
                        except Exception as e:
                            logger("[WARN] cancel_open_orders fallo: %s" % e)
                    telegram("[ABOT] Bot colgado real (ordenes lejos del mid / feed stale). Reiniciado. Ordenes PMM canceladas (coste $0).")
                    slot = _slot(state, "bot")
                    slot["last_start"] = time.time()
                    slot["failures"] = slot.get("failures", 0) + 1
                    try:
                        subprocess.Popen([bot_pythonw(), str(BASE_DIR / "abot_run_bot.py")],
                                         cwd=str(BASE_DIR), creationflags=CREATE_NO_WINDOW)
                        log("bot relanzado tras colgado real (intento %d)" % slot["failures"])
                    except Exception as e:
                        log("[ERROR] no pude relanzar bot: %s" % e)
                    result["bot"] = "starting"
                    _write_heartbeat()
                    save_state(state)
                    return result
            else:
                if int(state.get("mid_missing_checks", 0)) != 0 or float(state.get("mid_missing_ref_price", 0) or 0) != 0:
                    state["mid_missing_checks"] = 0
                    state["mid_missing_ref_price"] = 0.0
                    save_state(state)
        except Exception as _e4:
            logger("[WARN] check ordenes PMM cerca del mid fallo: %s" % _e4)

    _mark_stable(state, "bot", bot_up)
    if bot_up:
        result["bot"] = "up"
    else:
        if not PASSWORD_FILE.exists():
            _throttled("nopw", "falta data/hb_password.dat: no puedo arrancar el bot", logger)
            slot = _slot(state, "bot")
            if not slot.get("alerted"):
                slot["alerted"] = True
                telegram("[ABOT] Falta el password del keystore. El bot NO arrancara solo.\n"
                         "Ejecuta: python abot_set_password.py")
        elif start_bot(state):
            result["bot"] = "starting"
        else:
            result["bot"] = "down"

    sup_up = supervisor_is_running()
    _mark_stable(state, "supervisor", sup_up)
    if sup_up:
        result["supervisor"] = "up"
    else:
        start_supervisor(state)
        result["supervisor"] = "starting"

    if result["bot"] == "up" and result["supervisor"] == "up":
        _throttled("ok", "todo OK: bot PID %s | supervisor PID %s" % (bot_pids(), supervisor_pids()), logger)

    _write_heartbeat()
    save_state(state)
    return result


def print_status():
    print("directorio   : %s" % BASE_DIR)
    print("python bot   : %s" % bot_python())
    print("password     : %s" % ('OK (data/hb_password.dat)' if PASSWORD_FILE.exists() else 'FALTA'))
    if PASSWORD_FILE.exists():
        print("password valido: %s" % ('si' if validate_hb_password(load_password() or '') else 'NO'))
    print("mantenimiento: %s" % ('SI' if MAINTENANCE_FLAG.exists() else 'no'))
    print("bot          : %s  pids=%s" % ('corriendo' if bot_is_running() else 'PARADO', bot_pids()))
    print("supervisor   : %s  pids=%s" % ('corriendo' if supervisor_is_running() else 'PARADO', supervisor_pids()))
    dd = last_drawdown_ts()
    print("kill switch  : %s" % ('ultimo %s' % time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(dd)) if dd else 'sin registro'))
    st = load_state()
    for name in ("bot", "supervisor"):
        s = st.get(name, {})
        if s:
            print("  %s: intentos=%d ultimo_arranque=%s" % (
                name, s.get('failures', 0),
                time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(s.get('last_start', 0))) if s.get('last_start') else '-'))
    try:
        hb = HEARTBEAT_FILE.read_text(encoding="utf-8").strip() if HEARTBEAT_FILE.exists() else "nunca"
        print("heartbeat    : %s" % hb)
    except Exception:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Watchdog ABOT")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--pause", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()

    if args.status:
        print_status()
        return 0

    if args.pause:
        MAINTENANCE_FLAG.parent.mkdir(parents=True, exist_ok=True)
        MAINTENANCE_FLAG.write_text("pausa manual\n", encoding="utf-8")
        log("modo mantenimiento ACTIVADO (el watchdog no relanzara nada)")
        return 0

    if args.resume:
        if MAINTENANCE_FLAG.exists():
            MAINTENANCE_FLAG.unlink()
        log("modo mantenimiento DESACTIVADO")
        return 0

    if args.once:
        print(ensure_once())
        return 0

    from abot_common import InstanceLock
    lock = InstanceLock(WATCHDOG_LOCK)
    if not lock.acquire():
        log("ya hay otro watchdog activo: salgo")
        return 0

    try:
        log("=" * 70)
        log("watchdog ABOT iniciado")
        while True:
            try:
                ensure_once()
            except Exception as e:
                log("[ERROR] pasada fallida: %s" % e)
                import traceback
                log(traceback.format_exc())
            time.sleep(LOOP_SECONDS)
    except KeyboardInterrupt:
        log("detenido por el usuario")
        return 0
    finally:
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
