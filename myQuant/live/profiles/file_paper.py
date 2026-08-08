from __future__ import annotations

from datetime import datetime
import logging
from typing import Any, Callable, Dict, Mapping, Optional


logger = logging.getLogger(__name__)


class FileTickSource:
    def __init__(self, config: Mapping[str, Any]) -> None:
        from myQuant.live.data_simulator import DataSimulator

        self._config = config
        configured_symbol = str(
            config["instrument"].get("symbol", "") or ""
        ).strip()
        self.file_simulator = DataSimulator(
            config["data_source"]["filepath"],
            expected_symbol=configured_symbol,
        )
        self.on_tick_callback: Optional[
            Callable[[Dict[str, Any], str], None]
        ] = None
        self.on_connection_event: Optional[
            Callable[[str, Dict[str, Any]], None]
        ] = None
        self.streaming_mode = False
        self.last_price: Optional[float] = None
        self.connection_generation = 0

    def connect(self) -> None:
        if not self.file_simulator.load_data():
            raise RuntimeError(
                "FILE_PAPER could not load data_source.filepath: "
                f"{self.file_simulator.load_error or 'unknown ingestion error'}"
            )
        if self.file_simulator.detected_symbol:
            logger.info(
                "FILE_PAPER input validated: detected_symbol=%s | "
                "ticks=%d",
                self.file_simulator.detected_symbol,
                len(self.file_simulator.data)
                if self.file_simulator.data is not None
                else 0,
            )
        self.connection_generation = 1

    def disconnect(self) -> None:
        return None

    def get_next_tick(self) -> Optional[Dict[str, Any]]:
        tick = self.file_simulator.get_next_tick()
        return tick

    def get_last_price(self) -> Optional[float]:
        return self.last_price

    def heartbeat(self, now) -> None:
        return None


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


def build_source(config: Mapping[str, Any]) -> FileTickSource:
    return FileTickSource(config)


def build_executor(config: Mapping[str, Any]) -> PaperExecutor:
    return PaperExecutor()


def build_capital(config: Mapping[str, Any]) -> DummyCapital:
    return DummyCapital(config)
