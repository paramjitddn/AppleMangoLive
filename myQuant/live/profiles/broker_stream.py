from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, Dict, Mapping, Optional
from myQuant.utils.contract_snapshot import ContractSnapshot, parse_contract_snapshot

class BrokerStreamSource:
    def __init__(self, config: Mapping[str, Any]) -> None:
        self._config = config
        self.contract_snapshot: ContractSnapshot = parse_contract_snapshot(config)
        self._adapter = None
        self._broker_updates = None
        self.read_only_rehearsal = False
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
        self._adapter.read_only_rehearsal = self.read_only_rehearsal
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

    @property
    def broker_updates_active(self) -> bool:
        return self._broker_updates is not None

    def start_broker_updates(self, callback, capital) -> None:
        if self._config['run_profile'] != 'STREAM_LIVE':
            raise RuntimeError('Broker order/account updates require STREAM_LIVE')
        if self._broker_updates is not None:
            raise RuntimeError('Broker update service already exists')
        from myQuant.live.broker_order_updates import BrokerOrderUpdates
        adapter = self._adapter
        if adapter is None:
            raise RuntimeError('Broker stream must connect before account updates')
        self._broker_updates = BrokerOrderUpdates(
            account_id=adapter.credentials['client_code'],
            api_key=adapter.credentials['api_key'], session_info=adapter.session_info,
            read_account=adapter.fetch_account_state, read_capital=capital.refresh,
            callback=callback,
            refresh_interval=self._config['feed_health']['reconciliation_interval_sec'],
            capital_refresh_interval=self._config['feed_health']['margin_refresh_interval_sec'])
        self._broker_updates.start()

    def request_account_refresh(self, *, force=False) -> None:
        if self._broker_updates is None:
            raise RuntimeError('Broker updates have not started')
        self._broker_updates.request_refresh(force=force)

    def is_broker_account_current(self, revision: int) -> bool:
        return self._broker_updates is not None and self._broker_updates.is_current(revision)

    def is_broker_connection_current(self, epoch: int) -> bool:
        return self._broker_updates is not None and self._broker_updates.is_connection_current(epoch)

    def disconnect(self) -> None:
        if self._broker_updates is not None:
            self._broker_updates.stop()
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
