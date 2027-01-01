import time
from collections import Counter
from decimal import Decimal
from typing import List

from hummingbot.core.data_type.common import TradeType
from hummingbot.strategy_v2.controllers.market_making_controller_base import (
    MarketMakingControllerBase,
    MarketMakingControllerConfigBase,
)
from hummingbot.strategy_v2.executors.position_executor.data_types import PositionExecutorConfig
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction, ExecutorAction, StopExecutorAction
from hummingbot.strategy_v2.models.executors import CloseType

# Maximos executors llenos esperando take_profit por nivel. Con TP 1.8% las
# posiciones tardan en cerrar; sin tope se apilan, bloquean balance y disparan
# loops de "Not enough budget". 1 mantiene siempre una orden fresca en el nivel.
MAX_FILLED_PER_LEVEL = 1
BALANCE_BUFFER = Decimal("0.98")


class PMMSimpleConfig(MarketMakingControllerConfigBase):
    controller_name: str = "pmm_simple"


class PMMSimpleController(MarketMakingControllerBase):
    def __init__(self, config: PMMSimpleConfig, *args, **kwargs):
        super().__init__(config, *args, **kwargs)
        self.config = config
        self._last_skip_log = 0.0

    def get_executor_config(self, level_id: str, price: Decimal, amount: Decimal):
        trade_type = self.get_trade_type_from_level_id(level_id)
        return PositionExecutorConfig(
            timestamp=self.market_data_provider.time(),
            level_id=level_id,
            connector_name=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            entry_price=price,
            amount=amount,
            triple_barrier_config=self.config.triple_barrier_config,
            leverage=self.config.leverage,
            side=trade_type,
        )

    def get_levels_to_execute(self) -> List[str]:
        """
        Un nivel queda libre para reponer su orden de entrada cuando se llena,
        pero con tope de MAX_FILLED_PER_LEVEL posiciones esperando TP (para no
        acumular ordenes de cierre que bloqueen todo el balance disponible).
        """
        now = self.market_data_provider.time()
        unfilled = Counter()
        filled = Counter()
        blocked = []
        for executor in self.executors_info:
            level_id = (executor.custom_info or {}).get("level_id")
            if not level_id:
                continue
            if executor.is_active and not executor.is_trading:
                unfilled[level_id] += 1
            elif executor.is_active and executor.is_trading:
                filled[level_id] += 1
            elif (executor.close_type == CloseType.STOP_LOSS
                  and now - executor.close_timestamp < self.config.cooldown_time):
                blocked.append(level_id)
        occupied = set(blocked) | set(unfilled.keys())
        occupied |= {lid for lid, n in filled.items() if n >= MAX_FILLED_PER_LEVEL}
        return self.get_not_active_levels_ids(list(occupied))

    def create_actions_proposal(self) -> List[ExecutorAction]:
        """
        No crear executors si el balance libre no cubre la orden: evita el loop
        de 'Not enough budget' / -2010 que hacia reiniciar al watchdog.
        Si hay balance parcial suficiente (>=50% y >=10 USDT notional), reduce
        el monto para mantener el nivel activo (self-heal) en vez de dejarlo desnudo.
        """
        actions = super().create_actions_proposal()
        base, quote = self.config.trading_pair.split("-")
        result = []
        for action in actions:
            if isinstance(action, CreateExecutorAction):
                cfg = action.executor_config
                if isinstance(cfg, PositionExecutorConfig) and getattr(cfg, "level_id", None):
                    try:
                        price = Decimal(str(cfg.entry_price))
                        amount = Decimal(str(cfg.amount))
                        asset = quote if cfg.side == TradeType.BUY else base
                        required = price * amount if cfg.side == TradeType.BUY else amount
                        available = Decimal(str(
                            self.market_data_provider.get_available_balance(self.config.connector_name, asset)
                        )) * BALANCE_BUFFER
                        if available < required and required > 0:
                            # Intentar ajuste parcial para no dejar el nivel desnudo.
                            fit_ratio = available / required
                            min_notional_quote = Decimal("10")
                            fitted_amount = (amount * fit_ratio).quantize(Decimal("1")) if cfg.side == TradeType.SELL else (amount * fit_ratio)
                            fitted_notional = (price * fitted_amount) if cfg.side == TradeType.BUY else (price * fitted_amount)
                            if fit_ratio >= Decimal("0.50") and fitted_notional >= min_notional_quote and fitted_amount > 0:
                                cfg.amount = fitted_amount
                                self.logger().info(
                                    "Balance parcial para %s %s: ajusto nivel %s a %.2f USDT (%.0f%% del size)"
                                    % (cfg.side.name, cfg.connector_name, cfg.level_id, float(fitted_notional), float(fit_ratio * 100))
                                )
                            else:
                                now = time.time()
                                if now - self._last_skip_log > 60:
                                    self._last_skip_log = now
                                    self.logger().warning(
                                        "Sin balance libre para %s %s (necesita %.2f %s, libre %.2f): omito nivel %s"
                                        % (cfg.side.name, cfg.connector_name, required, asset, available, cfg.level_id)
                                    )
                                continue
                    except Exception as exc:
                        self.logger().warning("No pude verificar balance para crear executor: %s" % exc)
                        continue
            result.append(action)
        return result

    def executors_to_early_stop(self) -> List[ExecutorAction]:
        """
        Recentrar órdenes cuando el precio se mueve: si el mid se alejó y el precio
        de la orden ya no corresponde al spread actual, detener el executor para que
        se recree al nuevo precio. Evita órdenes 'lejanas' en mercado lateral/móvil.
        """
        actions: List[ExecutorAction] = []
        try:
            reference_price = Decimal(str(self.processed_data.get("reference_price", 0)))
        except Exception:
            reference_price = Decimal("0")
        if reference_price <= 0:
            return actions
        for executor in self.filter_executors(
            executors=self.executors_info,
            filter_func=lambda x: x.is_active and not x.is_trading,
        ):
            try:
                level_id = (executor.custom_info or {}).get("level_id")
                if not level_id:
                    continue
                desired_price, _ = self.get_price_and_amount(level_id)
                if desired_price <= 0:
                    continue
                current_price = Decimal(str(executor.config.entry_price))
                drift = abs(current_price - desired_price) / desired_price
                # Recentrar solo si el desfasaje supera el nivel 2 (0.8%):
                # 0.5% perseguía el precio antes de que el nivel 1 (~0.64%) pudiera llenar.
                # 1.0% > spread nivel 2 y < umbral watchdog (1.2% cerca del mid).
                if drift >= Decimal("0.010"):
                    actions.append(StopExecutorAction(controller_id=self.config.id, executor_id=executor.id))
            except Exception:
                continue
        return actions
