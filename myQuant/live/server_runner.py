from __future__ import annotations

from types import MappingProxyType
from typing import Any

from myQuant.live.runtime_composition import (
    PRODUCTION_FACTORIES,
    build_runtime_components,
)
from myQuant.live.trader import LiveTrader


class UnifiedForwardTestRunner:
    """Headless entry point using the same validated runtime composition."""

    def __init__(self, config: MappingProxyType[str, Any]) -> None:
        if not isinstance(config, MappingProxyType):
            raise TypeError(
                "UnifiedForwardTestRunner requires a validated, frozen config"
            )
        self.config = config
        self.components = build_runtime_components(
            config,
            PRODUCTION_FACTORIES,
        )
        self.trader = LiveTrader(config, self.components)

    def run(self) -> None:
        self.trader.start()

    def stop(self, reason: str = "Service Stop Requested") -> bool:
        return self.trader.stop(reason=reason)

    def wait_until_stopped(self, timeout: float | None = None) -> bool:
        return self.trader.wait_until_stopped(timeout=timeout)
