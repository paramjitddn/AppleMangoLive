from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from myQuant.live.profiles.broker_stream import BrokerStreamSource


class PaperExecutor:
    def preflight(self) -> None:
        return None


class DummyCapital:
    def __init__(self, config: Mapping[str, Any]) -> None:
        self._dummy_capital = float(
            config["capital"]["dummy_capital"]
        )

    def amount(self) -> float:
        return self._dummy_capital

    def refresh(self, now: datetime, *, force: bool = False):
        from myQuant.live.runtime_composition import CapitalObservation

        if now.tzinfo is None:
            raise ValueError("Capital observation time must be timezone-aware")
        return CapitalObservation(self._dummy_capital, now)


def build_source(config: Mapping[str, Any]) -> BrokerStreamSource:
    return BrokerStreamSource(config)


def build_executor(config: Mapping[str, Any]) -> PaperExecutor:
    return PaperExecutor()


def build_capital(config: Mapping[str, Any]) -> DummyCapital:
    return DummyCapital(config)
