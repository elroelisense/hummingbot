from decimal import Decimal
from typing import List

from hummingbot.strategy_v2.controllers.market_making_controller_base import (
    MarketMakingControllerBase,
    MarketMakingControllerConfigBase,
)
from hummingbot.strategy_v2.executors.position_executor.data_types import PositionExecutorConfig
from hummingbot.strategy_v2.models.executor_actions import ExecutorAction, StopExecutorAction


class PMMSimpleConfig(MarketMakingControllerConfigBase):
    controller_name: str = "pmm_simple"


class PMMSimpleController(MarketMakingControllerBase):
    def __init__(self, config: PMMSimpleConfig, *args, **kwargs):
        super().__init__(config, *args, **kwargs)
        self.config = config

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
