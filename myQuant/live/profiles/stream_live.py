from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Optional


def build_source(config: Mapping[str, Any]) -> Any:
    from myQuant.live.profiles.broker_stream import BrokerStreamSource

    return BrokerStreamSource(config)


class BrokerExecutorNotEnabled:
    def preflight(self) -> None:
        raise RuntimeError(
            "STREAM_LIVE execution remains intentionally locked until the "
            "refactor is complete, tested, and explicitly approved"
        )


class BrokerAvailableCapital:
    def __init__(self, config: Mapping[str, Any]) -> None:
        if config["run_profile"] != "STREAM_LIVE":
            raise ValueError(
                "BrokerAvailableCapital requires STREAM_LIVE"
            )
        self._connection: Optional[Any] = None
        self._available_capital: Optional[float] = None
        self._as_of: Optional[datetime] = None
        self._refresh_interval = float(
            config["feed_health"]["margin_refresh_interval_sec"]
        )

    def bind_connection(self, connection: Any) -> None:
        if connection is None:
            raise ValueError("Broker connection cannot be None")
        self._connection = connection

    def amount(self) -> float:
        if self._available_capital is None:
            raise RuntimeError(
                "Available Capital has not been observed by Feed Health"
            )
        return self._available_capital

    def refresh(
        self,
        now: datetime,
        *,
        force: bool = False,
    ):
        from myQuant.live.runtime_composition import CapitalObservation

        if now.tzinfo is None:
            raise ValueError("Capital observation time must be timezone-aware")
        if self._connection is None:
            raise RuntimeError("Broker Available Capital is not bound to the stream session")
        if (
            not force
            and self._as_of is not None
            and (now - self._as_of).total_seconds() < self._refresh_interval
        ):
            assert self._available_capital is not None
            return CapitalObservation(self._available_capital, self._as_of)

        response = self._connection.rmsLimit()
        if not isinstance(response, Mapping):
            raise RuntimeError(
                "Broker RMS funds response must be a mapping"
            )
        if response["status"] is not True:
            raise RuntimeError(
                "Broker RMS funds request failed: "
                f"{response['message']} ({response['errorcode']})"
            )
        data = response["data"]
        if not isinstance(data, Mapping):
            raise RuntimeError(
                "Broker RMS funds response is missing data"
            )
        available_capital = float(data["availablecash"])
        if available_capital <= 0.0:
            raise RuntimeError(
                "Broker available capital must be greater than zero"
            )
        self._available_capital = available_capital
        self._as_of = now
        return CapitalObservation(available_capital, now)


def build_executor(config: Mapping[str, Any]) -> BrokerExecutorNotEnabled:
    return BrokerExecutorNotEnabled()


def build_capital(config: Mapping[str, Any]) -> BrokerAvailableCapital:
    return BrokerAvailableCapital(config)
