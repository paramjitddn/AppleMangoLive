from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, Dict, Mapping, Optional
from myQuant.utils.contract_snapshot import ContractSnapshot, parse_contract_snapshot

class BrokerStreamSource:
    def __init__(self, config: Mapping[str, Any]) -> None:
        self._config = config
        self.contract_snapshot: ContractSnapshot = parse_contract_snapshot(config)
        self._adapter = None
        self.gui_notification_callback: Optional[
            Callable[[str, Dict[str, Any]], None]
        ] = None
        self.on_tick_callback: Optional[
            Callable[[Dict[str, Any], str], None]
        ] = None
        self.on_connection_event: Optional[
            Callable[[str, Dict[str, Any]], None]
        ] = None

    @property
    def connection_generation(self) -> int:
        if self._adapter is None:
            return 0
        return int(self._adapter.connection_generation)

    @property
    def contract_snapshot_status(self) -> ContractSnapshot:
        return self.contract_snapshot

    def connect(self, runtime_start: datetime) -> None:
        from myQuant.live.broker_adapter import BrokerAdapter

        self._adapter = BrokerAdapter(self._config, runtime_start)
        self._adapter.lot_size = self.contract_snapshot.lot_size
        self._adapter.tick_size = self.contract_snapshot.tick_size
        self._adapter.gui_notification_callback = (
            self.gui_notification_callback
        )
        self._adapter.on_tick_callback = self.on_tick_callback
        self._adapter.connection_event_callback = (
            self.on_connection_event
        )
        self._adapter.connect()

    def disconnect(self) -> None:
        if self._adapter is not None:
            self._adapter.disconnect()

    def get_tick_capture_status(self) -> Optional[Dict[str, Any]]:
        """Expose broker-side CSV capture health to session finalization."""
        if self._adapter is None:
            return None
        return self._adapter.get_tick_capture_status()

    def get_next_tick(self) -> Optional[Dict[str, Any]]:
        if self._adapter is None:
            raise RuntimeError("Broker stream source is not connected")
        return self._adapter.get_next_tick()

    def __getattr__(self, name: str) -> Any:
        if self._adapter is None:
            raise AttributeError(name)
        return getattr(self._adapter, name)
