from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Callable, Dict, Mapping, Optional, Protocol

from myQuant.config.defaults import F38_B_POLICY
from myQuant.utils.config_helper import RunProfile, calculate_config_hash
from myQuant.live.execution_contract import ExecutionGateway


class TickSource(Protocol):
    on_tick_callback: Optional[Callable[[Dict[str, Any], str], None]]
    on_connection_event: Optional[
        Callable[[str, Dict[str, Any]], None]
    ]

    @property
    def connection_generation(self) -> int: ...

    def connect(self) -> None: ...

    def disconnect(self) -> None: ...

    def get_next_tick(self) -> Optional[Dict[str, Any]]: ...


class CapitalProvider(Protocol):
    def amount(self) -> float: ...

    def refresh(
        self,
        now: datetime,
        *,
        force: bool = False,
    ) -> "CapitalObservation": ...


@dataclass(frozen=True)
class CapitalObservation:
    available_capital: float | Decimal
    as_of: datetime


@dataclass(frozen=True)
class RuntimeComponents:
    profile: RunProfile
    source: TickSource
    executor: ExecutionGateway
    capital: CapitalProvider


@dataclass(frozen=True)
class RuntimeFactories:
    file_source: Callable[[Mapping[str, Any]], TickSource]
    broker_stream_source: Callable[[Mapping[str, Any]], TickSource]
    paper_executor: Callable[[Mapping[str, Any]], ExecutionGateway]
    broker_executor: Callable[[Mapping[str, Any]], ExecutionGateway]
    dummy_capital: Callable[[Mapping[str, Any]], CapitalProvider]
    broker_capital: Callable[[Mapping[str, Any]], CapitalProvider]


def build_runtime_components(
    config: Mapping[str, Any],
    factories: RuntimeFactories,
) -> RuntimeComponents:
    if not isinstance(config, MappingProxyType):
        raise TypeError(
            "build_runtime_components requires a validated, frozen configuration"
        )

    profile = RunProfile(config["run_profile"])
    # Reject stale previews and cross-profile policies before creating any source.
    if "file_policy" in config and (
        profile is not RunProfile.FILE_PAPER
        or config["data_source"]["kind"] != "FILE"
        or config["execution"]["kind"] != "PAPER"
        or config["capital"]["kind"] != "DUMMY"
        or calculate_config_hash(config["file_policy"]) != calculate_config_hash(F38_B_POLICY)
        or config.get("file_apple_protection") is not True
        or config["risk"]["zone_sizing"]["enabled"] is not True
    ):
        raise ValueError("F38-B requires the complete FILE_PAPER policy and dummy capital")

    if profile is RunProfile.FILE_PAPER:
        return RuntimeComponents(
            profile=profile,
            source=factories.file_source(config),
            executor=factories.paper_executor(config),
            capital=factories.dummy_capital(config),
        )

    if profile is RunProfile.STREAM_PAPER:
        return RuntimeComponents(
            profile=profile,
            source=factories.broker_stream_source(config),
            executor=factories.paper_executor(config),
            capital=factories.dummy_capital(config),
        )

    if profile is RunProfile.STREAM_LIVE:
        return RuntimeComponents(
            profile=profile,
            source=factories.broker_stream_source(config),
            executor=factories.broker_executor(config),
            capital=factories.broker_capital(config),
        )

    raise AssertionError(f"Unhandled validated run profile: {profile}")


def _file_source(config: Mapping[str, Any]) -> TickSource:
    from myQuant.live.profiles.file_paper import build_source

    return build_source(config)


def _broker_stream_source(config: Mapping[str, Any]) -> TickSource:
    profile = RunProfile(config["run_profile"])
    if profile is RunProfile.STREAM_PAPER:
        from myQuant.live.profiles.stream_paper import build_source

        return build_source(config)
    if profile is RunProfile.STREAM_LIVE:
        from myQuant.live.profiles.stream_live import build_source

        return build_source(config)
    raise AssertionError(f"Broker stream is unavailable for profile: {profile}")


def _paper_executor(config: Mapping[str, Any]) -> ExecutionGateway:
    profile = RunProfile(config["run_profile"])
    if profile is RunProfile.FILE_PAPER:
        from myQuant.live.profiles.file_paper import build_executor

        return build_executor(config)
    if profile is RunProfile.STREAM_PAPER:
        from myQuant.live.profiles.stream_paper import build_executor

        return build_executor(config)
    raise AssertionError(f"Paper execution is unavailable for profile: {profile}")


def _broker_executor(config: Mapping[str, Any]) -> ExecutionGateway:
    from myQuant.live.profiles.stream_live import build_executor

    return build_executor(config)


def _dummy_capital(config: Mapping[str, Any]) -> CapitalProvider:
    profile = RunProfile(config["run_profile"])
    if profile is RunProfile.FILE_PAPER:
        from myQuant.live.profiles.file_paper import build_capital

        return build_capital(config)
    if profile is RunProfile.STREAM_PAPER:
        from myQuant.live.profiles.stream_paper import build_capital

        return build_capital(config)
    raise AssertionError(f"Dummy capital is unavailable for profile: {profile}")


def _broker_capital(config: Mapping[str, Any]) -> CapitalProvider:
    from myQuant.live.profiles.stream_live import build_capital

    return build_capital(config)


PRODUCTION_FACTORIES = RuntimeFactories(
    file_source=_file_source,
    broker_stream_source=_broker_stream_source,
    paper_executor=_paper_executor,
    broker_executor=_broker_executor,
    dummy_capital=_dummy_capital,
    broker_capital=_broker_capital,
)
