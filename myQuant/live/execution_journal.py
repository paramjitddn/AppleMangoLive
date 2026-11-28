"""Durable intent for one pilot entry. Broker observations own execution state."""
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import logging
import os
from pathlib import Path
import re
from secrets import token_hex
from threading import Lock

from myQuant.core.daily_risk import DailyRisk
from myQuant.live.angel_buy_cancellation import (
    AngelBuyCancellation, AngelOrderCancellation, CancellationOutcome, CancellationResult,
)
from myQuant.live.angel_limit_placement import (
    AngelLimitPlacement, PlacementOutcome, PlacementResult, parse_angel_order_id,
)
from myQuant.live.angel_limit_modification import AngelLimitModification
from myQuant.live.angel_policy import IST
from myQuant.live.execution_contract import (
    OrderKind, OrderObservation, OrderRequest, OrderStatus, Side, aware, decimal_value, identifier,
)
from myQuant.live.profiles.stream_live import BrokerAccountView

logger = logging.getLogger(__name__)


class JournalError(RuntimeError):
    pass


class BrokerWriteThrottled(JournalError):
    pass


def _stop_prices(action):
    """Return the working limit and the only pending candidate price."""
    current = Decimal(action['request']['limit_price'])
    for attempt in action.get('amendments', ()):
        if attempt['phase'] == 'APPLIED':
            current = Decimal(attempt['to'])
        elif attempt['phase'] == 'PENDING':
            return current, Decimal(attempt['to'])
    return current, None


def _released_stop_limit_matches(action, order):
    request = action['request']
    contract = request['contract']
    return (order.order_id == action.get('triggered_order_id', action['order_id'])
            and order.parent_order_id == (action['order_id'] if 'triggered_order_id' in action else None)
            and (order.symbol, order.token, order.exchange, order.product, order.side,
                 order.quantity, order.kind, order.variety, order.validity)
            == (contract['symbol'], contract['token'], contract['exchange'], request['product'], 'SELL',
                request['quantity'], 'LIMIT', 'NORMAL', request['validity'])
            and order.limit_price is not None and order.limit_price in _stop_prices(action))


def request_record(request: OrderRequest) -> dict:
    contract = request.contract
    return {
        'intent_id': request.intent_id, 'account_id': request.account_id,
        'side': request.side.value, 'quantity': request.quantity, 'kind': request.kind.value,
        'created_at': request.created_at.astimezone(timezone.utc).isoformat(),
        'limit_price': None if request.limit_price is None else format(request.limit_price.normalize(), 'f'),
        'trigger_price': None if request.trigger_price is None else format(request.trigger_price.normalize(), 'f'),
        'reason': request.reason, 'product': request.product,
        'validity': request.validity, 'tag': request.tag,
        'contract': {
            'symbol': contract.symbol, 'token': contract.token,
            'exchange': contract.exchange, 'underlying': contract.underlying,
            'instrument_type': contract.instrument_type, 'expiry': contract.expiry.isoformat(),
            'lot_size': contract.lot_size, 'tick_size': format(contract.tick_size.normalize(), 'f'),
            'freeze_quantity': contract.freeze_quantity,
        },
    }


class IntentJournal:
    def __init__(self, directory: Path, *, account_id: str, run_profile: str, authorization_id: str):
        identifier(account_id, 'account_id')
        identifier(authorization_id, 'authorization_id')
        if run_profile not in ('FILE_PAPER', 'STREAM_LIVE'):
            raise ValueError('Journal requires an explicit paper-provider test or live pilot')
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(account_id.encode('utf-8')).hexdigest()
        self.path = directory / (key + '.json')
        self._pid = os.getpid()
        self._lock = (directory / (key + '.lock')).open('a+b')
        self._entry_submission_lock = Lock()
        self._live_placement_in_flight: str | None = None
        self._closed = False
        self.fault = None
        self._state = {
            'schema_version': 1, 'account_id': account_id, 'run_profile': run_profile,
            'authorization_id': authorization_id, 'entry_claim': None,
            'orders': {}, 'cancellations': {}, 'flatten': None, 'daily_risk': None,
        }
        try:
            self._acquire_lock()
        except OSError as exc:
            self.close()
            raise JournalError('Another process owns this account journal') from exc
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding='utf-8'))
                self._validate(loaded)
                self._state = loaded
            except (ValueError, TypeError, KeyError, OSError) as exc:
                # Preserve damaged storage. Never silently recreate a permission.
                self.fault = f'Journal recovery required: {exc}'
                logger.critical(self.fault)
        else:
            try:
                self._save(self.state, required=True)
            except JournalError:
                self.close()
                raise

    def _acquire_lock(self) -> None:
        if os.name == 'nt':
            import msvcrt
            self._lock.seek(0, os.SEEK_END)
            if self._lock.tell() == 0:
                self._lock.write(b'0')
                self._lock.flush()
            self._lock.seek(0)
            msvcrt.locking(self._lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(self._lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def ensure_open(self) -> None:
        if self._closed or self._pid != os.getpid():
            raise JournalError('Journal mutation requires its active owner process')

    @property
    def state(self) -> dict:
        return deepcopy(self._state)

    def _validate(self, state: dict) -> None:
        if not isinstance(state, dict) or set(state) != set(self._state):
            raise ValueError('Invalid journal schema')
        if type(state['schema_version']) is not int:
            raise ValueError('Invalid journal schema version')
        for field in ('schema_version', 'account_id', 'run_profile', 'authorization_id'):
            if state[field] != self._state[field]:
                raise ValueError(f'Journal {field} does not match this run')
        if not isinstance(state['orders'], dict) or not isinstance(state['cancellations'], dict):
            raise ValueError('Invalid journal actions')
        buys = []
        for intent, action in state['orders'].items():
            identifier(intent, 'intent_id')
            required = {'request', 'order_id', 'phase'}
            extra = (
                {'unique_order_id', 'placement_rejection', 'submitted_at', 'triggered_order_id',
                 'tp1_handoff', 'tp2_handoff', 'tp1_quantity', 'amendments', 'replacement'}
                if state['run_profile'] == 'STREAM_LIVE' else set()
            )
            if (not required <= set(action) <= required | extra
                    or action['phase'] not in ('UNKNOWN', 'ACKNOWLEDGED', 'TERMINAL')):
                raise ValueError('Invalid journal order outcome')
            request = action['request']
            if request['intent_id'] != intent or request['account_id'] != state['account_id']:
                raise ValueError('Journal request identity changed')
            if request['side'] not in ('BUY', 'SELL'):
                raise ValueError('Invalid journal side')
            if 'submitted_at' in action:
                submitted_at = datetime.fromisoformat(action['submitted_at'])
                aware(submitted_at)
                if not re.fullmatch(r'Q[0-9a-f]{18}', request['tag']):
                    raise ValueError('Invalid journal order correlation tag')
                created_at = datetime.fromisoformat(request['created_at'])
                aware(created_at)
                if (submitted_at < created_at
                        or submitted_at.astimezone(IST).date() != created_at.astimezone(IST).date()):
                    raise ValueError('Invalid journal order submission time')
            if 'placement_rejection' in action:
                rejection = action['placement_rejection']
                if (action['phase'] != 'TERMINAL'
                        or action['order_id'] is not None or 'unique_order_id' in action
                        or not isinstance(rejection, dict) or set(rejection) != {'error_code', 'reason'}):
                    raise ValueError('Invalid journal placement rejection')
                identifier(rejection['error_code'], 'placement error code')
                identifier(rejection['reason'], 'placement rejection reason')
            elif action['phase'] != 'UNKNOWN':
                identifier(action['order_id'], 'order_id')
            elif action['order_id'] is not None or 'unique_order_id' in action:
                raise ValueError('Unknown action has an unexpected broker identifier')
            if 'unique_order_id' in action:
                identifier(action['unique_order_id'], 'unique_order_id')
            if 'triggered_order_id' in action:
                identifier(action['triggered_order_id'], 'triggered_order_id')
                if (request['kind'] != OrderKind.STOP_LIMIT.value or action['order_id'] is None
                        or action['triggered_order_id'] == action['order_id']):
                    raise ValueError('Invalid journal stop child identity')
            if 'amendments' in action:
                if request['kind'] != OrderKind.STOP_LIMIT.value or not isinstance(action['amendments'], list):
                    raise ValueError('Invalid journal stop amendments')
                current = decimal_value(request['limit_price'], 'stop limit', positive=True)
                attempts = action['amendments']
                for index, attempt in enumerate(attempts):
                    if (set(attempt) != {'order_id', 'at', 'from', 'to', 'phase', 'outcome', 'error_code'}
                            or attempt['order_id'] != action.get('triggered_order_id', action['order_id'])
                            or attempt['phase'] not in ('PENDING', 'APPLIED', 'REJECTED', 'SETTLED')
                            or attempt['outcome'] not in (None, 'ACKNOWLEDGED', 'REJECTED', 'SUBMISSION_UNKNOWN')
                            or (attempt['phase'] == 'PENDING' and index != len(attempts) - 1)):
                        raise ValueError('Invalid stop amendment outcome')
                    aware(datetime.fromisoformat(attempt['at']))
                    proposed = decimal_value(attempt['to'], 'requested stop limit', positive=True)
                    if decimal_value(attempt['from'], 'prior stop limit', positive=True) != current or proposed >= current:
                        raise ValueError('Invalid stop amendment price sequence')
                    if attempt['phase'] == 'APPLIED':
                        current = proposed
            if 'replacement' in action:
                plan = action['replacement']
                attempts = action.get('amendments')
                if (set(plan) != {'intent_id', 'order_id', 'at', 'settled_at'}
                        or not attempts or attempts[-1]['phase'] != 'REJECTED'
                        or plan['order_id'] != action.get('triggered_order_id', action['order_id'])):
                    raise ValueError('Invalid protective replacement plan')
                identifier(plan['intent_id'], 'protective replacement intent')
                started = datetime.fromisoformat(plan['at'])
                aware(started)
                if plan['settled_at'] is not None:
                    settled = datetime.fromisoformat(plan['settled_at'])
                    aware(settled)
                    if settled < started or action['phase'] != 'TERMINAL':
                        raise ValueError('Invalid protective replacement settlement')
            if 'tp1_quantity' in action:
                quantity = action['tp1_quantity']
                if (request['side'] != 'BUY' or type(quantity) is not int
                        or not 0 < quantity <= request['quantity'] or quantity % request['contract']['lot_size']):
                    raise ValueError('Invalid journal TP1 allocation')
            handoff_keys = {'tp1_handoff', 'tp2_handoff'} & set(action)
            if len(handoff_keys) > 1:
                raise ValueError('A stop cannot have multiple target handoffs')
            for handoff_key in handoff_keys:
                handoff = action[handoff_key]
                if (request['kind'] != OrderKind.STOP_LIMIT.value or action['order_id'] is None
                        or set(handoff) != {'id', 'started_at', 'working_seconds', 'deadline', 'decision'}
                        or type(handoff['working_seconds']) is not int or handoff['working_seconds'] <= 0
                        or handoff['decision'] not in ('TARGET', 'RESTORE', 'PROTECT')):
                    raise ValueError('Invalid target handoff')
                identifier(handoff['id'], 'target handoff ID')
                started = datetime.fromisoformat(handoff['started_at'])
                aware(started)
                if handoff['deadline'] is not None:
                    deadline = datetime.fromisoformat(handoff['deadline'])
                    aware(deadline)
                    if deadline <= started:
                        raise ValueError('Invalid target deadline')
            if request['side'] == 'BUY':
                buys.append(intent)
        if len(buys) > 1 or state['entry_claim'] != (buys[0] if buys else None):
            raise ValueError('Journal pilot claim contradicts its entry')
        for order_id, action in state['cancellations'].items():
            identifier(order_id, 'order_id')
            required = {'at', 'resolved'}
            extra = {'outcome', 'error_code'} if state['run_profile'] == 'STREAM_LIVE' else set()
            if not required <= set(action) <= required | extra or type(action['resolved']) is not bool:
                raise ValueError('Invalid cancellation intent')
            aware(datetime.fromisoformat(action['at']))
            if 'outcome' in action:
                outcome = CancellationOutcome(action['outcome'])
                if outcome is CancellationOutcome.REJECTED:
                    identifier(action.get('error_code'), 'cancellation error code')
                elif 'error_code' in action:
                    raise ValueError('Unexpected cancellation error code')
            elif 'error_code' in action:
                raise ValueError('Cancellation error code has no outcome')
        flatten = state['flatten']
        if flatten is not None:
            if set(flatten) != {'reason', 'at'} or not isinstance(flatten['reason'], str) or not flatten['reason']:
                raise ValueError('Invalid flatten intent')
            aware(datetime.fromisoformat(flatten['at']))
        risk = state['daily_risk']
        if risk is not None:
            DailyRisk(risk['percent']).restore(risk, date.fromisoformat(risk['trading_date']))

    def _save(self, state: dict, *, required: bool = False) -> None:
        self.ensure_open()
        if state == self._state and not self.fault and not required:
            return
        self._state = state
        if self.fault:
            if required:
                raise JournalError(self.fault)
            return
        temporary = self.path.with_suffix('.json.tmp')
        try:
            payload = json.dumps(state, sort_keys=True, allow_nan=False).encode('utf-8')
            with temporary.open('wb') as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            if os.name != 'nt':
                descriptor = os.open(str(self.path.parent), os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        except (OSError, ValueError) as exc:
            self.fault = f'Journal write failed: {exc}'
            logger.critical(self.fault)
            if required:
                raise JournalError(self.fault) from exc

    def entry_block_reason(self) -> str | None:
        if self.fault:
            return self.fault
        if self._state['entry_claim'] is not None:
            return 'The one-use pilot entry permission is already claimed'
        if self._state['flatten'] is not None:
            return 'A persisted flatten instruction is outstanding'
        return None

    def observe_order(self, order: OrderObservation) -> None:
        self.ensure_open()
        if not isinstance(order, OrderObservation) or order.request.account_id != self._state['account_id']:
            raise JournalError('Order observation belongs to a different account')
        state = self.state
        action = state['orders'].get(order.request.intent_id)
        if action is not None:
            if action['request'] != request_record(order.request):
                raise JournalError('Order observation contradicts its recorded request')
            if 'placement_rejection' in action:
                raise JournalError('Order observation contradicts a recorded placement rejection')
            if action['order_id'] not in (None, order.order_id):
                raise JournalError('Broker order identity changed')
            if action['phase'] == 'TERMINAL' and order.working:
                raise JournalError('A working observation contradicts a terminal order')
            if order.status != OrderStatus.SUBMISSION_UNKNOWN:
                action['order_id'] = order.order_id
                if state['run_profile'] == 'STREAM_LIVE':
                    if action['phase'] != 'TERMINAL':
                        action['phase'] = 'ACKNOWLEDGED'
                else:
                    action['phase'] = 'ACKNOWLEDGED' if order.working else 'TERMINAL'
        if (state['run_profile'] != 'STREAM_LIVE' and not order.working
                and order.order_id in state['cancellations']):
            state['cancellations'][order.order_id]['resolved'] = True
        self._save(state)

    def observe_orders(self, orders: tuple[OrderObservation, ...]) -> None:
        # Refresh exact known IDs. A lost acknowledgement needs explicitly
        # confirmed identity, never a guessed symbol/quantity match.
        if (not isinstance(orders, tuple) or not all(isinstance(order, OrderObservation)
                and order.request.account_id == self._state['account_id'] for order in orders)):
            raise JournalError('Invalid provider order observations')
        known = {action['order_id'] for action in self._state['orders'].values() if action['order_id']}
        for order in orders:
            if order.order_id in known or order.order_id in self._state['cancellations']:
                self.observe_order(order)

    def observe_broker_view(self, view, *, settled_order_ids=(), observed_at=None) -> None:
        if not isinstance(view, BrokerAccountView) or view.account_id != self._state['account_id']:
            raise JournalError('Broker account view does not match the journal')
        confirmed_at = view.as_of if observed_at is None else observed_at
        state = self.state
        broker_orders = {order.order_id: order for order in view.orders}
        handoff_orders = {}
        for stop_intent, action in state['orders'].items():
            for target in (1, 2):
                handoff = action.get(f'tp{target}_handoff')
                if handoff is not None:
                    handoff_id = handoff['id']
                    handoff_orders[stop_intent] = target, handoff_id
                    for leg in ('target', 'restore', 'protect'):
                        handoff_orders[f'{handoff_id}/{leg}'] = target, handoff_id
        settlements = []
        completed_amendments = []
        replaced_orders = []
        for order in view.orders:
            if order.terminal and order.order_id in settled_order_ids:
                for intent_id, action in state['orders'].items():
                    if action.get('triggered_order_id', action['order_id']) == order.order_id:
                        if action['phase'] != 'TERMINAL' and intent_id in handoff_orders:
                            settlements.append((handoff_orders[intent_id], intent_id, order))
                        action['phase'] = 'TERMINAL'
                        plan = action.get('replacement')
                        if (plan is not None and plan['settled_at'] is None
                                and confirmed_at >= datetime.fromisoformat(plan['at'])):
                            plan['settled_at'] = confirmed_at.isoformat()
                            replaced_orders.append((plan['intent_id'], order.order_id, order.status,
                                                    order.filled_quantity))
                        attempts = action.get('amendments')
                        if attempts and attempts[-1]['phase'] == 'PENDING':
                            attempts[-1]['phase'] = 'SETTLED'
                            completed_amendments.append(order)
                        parent_id = action['order_id']
                        parent = broker_orders.get(parent_id)
                        if parent_id in state['cancellations'] and parent is not None and parent.terminal:
                            state['cancellations'][parent_id]['resolved'] = True
                if order.order_id in state['cancellations']:
                    state['cancellations'][order.order_id]['resolved'] = True
        self._save(state)
        if not self.fault:
            for replacement_id, old_order_id, status, filled in replaced_orders:
                logger.info('[BSL REPLACE] event=old_order_settled replacement_intent=%s old_order=%s status=%s filled=%s',
                            replacement_id, old_order_id, status, filled)
            for order in completed_amendments:
                logger.info('[BSL REPRICE] event=order_settled order=%s status=%s filled=%s',
                            order.order_id, order.status, order.filled_quantity)
            for (target, handoff_id), intent_id, order in settlements:
                logger.info('[TP%d HANDOFF] event=broker_settled handoff=%s intent=%s order=%s status=%s filled=%s',
                            target, handoff_id, intent_id, order.order_id, order.status, order.filled_quantity)

    def submit_live_entry(
        self,
        placement: AngelLimitPlacement,
        request: OrderRequest,
        *,
        at: datetime,
        account_view: Callable[[datetime], BrokerAccountView | None],
        request_refresh: Callable[[], None],
        check_risk: Callable[[BrokerAccountView], None] | None = None,
    ) -> PlacementResult:
        """Place one journaled BUY using the engine's current broker view."""
        return self._submit_live_limit(
            placement, request, side=Side.BUY, at=at, account_view=account_view, request_refresh=request_refresh,
            check_risk=check_risk,
        )

    def submit_live_exit(
        self,
        placement: AngelLimitPlacement,
        request: OrderRequest,
        *,
        at: datetime,
        account_view: Callable[[datetime], BrokerAccountView | None],
        request_refresh: Callable[[], None],
    ) -> PlacementResult:
        """Place one journaled SELL against the current broker-confirmed long."""
        return self._submit_live_limit(
            placement, request, side=Side.SELL, at=at, account_view=account_view, request_refresh=request_refresh,
        )

    def submit_live_protection(
        self,
        placement: AngelLimitPlacement,
        request: OrderRequest,
        *,
        at: datetime,
        account_view: Callable[[datetime], BrokerAccountView | None],
        request_refresh: Callable[[], None],
    ) -> PlacementResult:
        """Reserve the full confirmed long for one broker-held stop-limit."""
        return self._submit_live_limit(
            placement, request, side=Side.SELL, at=at, account_view=account_view,
            request_refresh=request_refresh, protective=True,
        )

    def _submit_live_limit(
        self,
        placement: AngelLimitPlacement,
        request: OrderRequest,
        *,
        side: Side,
        at: datetime,
        account_view: Callable[[datetime], BrokerAccountView | None],
        request_refresh: Callable[[], None],
        protective: bool = False,
        check_risk: Callable[[BrokerAccountView], None] | None = None,
    ) -> PlacementResult:
        """Use the engine's fresh account view and its rate-limited refresh scheduler."""
        self.ensure_open()
        if self._state['run_profile'] != 'STREAM_LIVE' or not isinstance(placement, AngelLimitPlacement):
            raise JournalError('A live journal and Angel One LIMIT adapter are required')
        if not isinstance(request, OrderRequest) or request.side != side:
            raise JournalError(f'This placement path only admits {side.value} orders')
        if request.account_id != self._state['account_id']:
            raise JournalError('Request belongs to a different account')

        # This value is compared exactly with a broker-returned tag.
        request = replace(request, tag=f'Q{token_hex(9)}')
        reserved = False

        def reserve() -> None:
            nonlocal reserved
            with self._entry_submission_lock:
                self.ensure_open()
                if request.intent_id in self._state['orders']:
                    raise JournalError('This intent was already recorded; automatic resend is forbidden')
                if side is Side.BUY:
                    reason = self.entry_block_reason()
                    if reason:
                        raise JournalError(reason)
                reasons = self.blockers()
                if reasons:
                    raise JournalError(reasons[0])
                if self._live_placement_in_flight is not None:
                    raise JournalError('An order placement is still in flight')
                view = account_view(at)
                if (not isinstance(view, BrokerAccountView) or view.account_id != request.account_id
                        or view.as_of > at or view.as_of.astimezone(IST).date() != at.astimezone(IST).date()):
                    raise JournalError('A current broker account observation is required')
                if side is Side.BUY:
                    reasons = view.completion_blockers()
                    if reasons:
                        raise JournalError(reasons[0])
                    if check_risk is not None:
                        check_risk(view)
                else:
                    quantity = self._check_live_exit(request, view)
                    if protective and request.quantity != quantity:
                        raise JournalError('The protective stop must cover the full broker-confirmed long')
                self._check_broker_write_budget(at, 'place')
                self._record_submission(request, submitted_at=at)
                self._live_placement_in_flight = request.intent_id
                reserved = True

        try:
            dispatch = placement.place_protection if protective else placement.place
            result = dispatch(request, at=at, before_send=reserve)
            result = self._record_placement_result(request.intent_id, result)
        finally:
            if reserved:
                with self._entry_submission_lock:
                    self._live_placement_in_flight = None
        if result.outcome == PlacementOutcome.SUBMISSION_UNKNOWN or (
            protective and result.outcome == PlacementOutcome.ACKNOWLEDGED
        ):
            try:
                request_refresh()
            except Exception:
                logger.warning('%s placement could not queue the broker account refresh', side.value)
        return result

    def _check_live_exit(self, request: OrderRequest, view: BrokerAccountView) -> int:
        entry = self._state['orders'].get(self._state['entry_claim'])
        contract = request.contract
        if (entry is None or entry['phase'] != 'TERMINAL' or entry['order_id'] is None
                or entry['request']['contract'] != request_record(request)['contract']
                or entry['request']['product'] != request.product
                or datetime.fromisoformat(entry['request']['created_at']).astimezone(IST).date()
                != view.as_of.astimezone(IST).date()):
            raise JournalError('A settled BUY for the exact contract is required')
        if any(not order.terminal for order in view.orders):
            raise JournalError('Broker reports unresolved orders')
        reason = view.trade_reconciliation_blocker()
        if reason:
            raise JournalError(reason)
        position = next((
            row for row in view.positions
            if (row.symbol, row.token, row.exchange, row.product)
            == (contract.symbol, contract.token, contract.exchange, request.product)
        ), None)
        if position is None or position.net_quantity < request.quantity:
            raise JournalError('Exit exceeds the broker-confirmed long position')

        # The position book supplies the quantity. Trade identities prove it
        # belongs to this journal, including reductions already completed.
        known_orders = {
            action.get('triggered_order_id', action['order_id']): action['request']
            for action in self._state['orders'].values()
            if action['order_id'] is not None
        }
        visible = {order.order_id: order for order in view.orders}
        trades = [
            trade for trade in view.trades
            if (trade.symbol, trade.exchange, trade.product) == (contract.symbol, contract.exchange, request.product)
        ]
        if (any(order_id not in visible or visible[order_id].filled_quantity > record['quantity']
                for order_id, record in known_orders.items())
                or not any(trade.order_id == entry['order_id'] and trade.side is Side.BUY for trade in trades)
                or any(known_orders.get(trade.order_id, {}).get('side') != trade.side.value for trade in trades)):
            raise JournalError('Broker fills do not establish ownership of the long position')
        return position.net_quantity

    def _check_broker_write_budget(self, at: datetime, operation: str) -> None:
        """Count this account journal's durable place, cancel and modify attempts."""
        writes = [
            ('cancel', datetime.fromisoformat(action['at']))
            for action in self._state['cancellations'].values()
        ]
        for action in self._state['orders'].values():
            if 'submitted_at' in action:
                writes.append(('place', datetime.fromisoformat(action['submitted_at'])))
            writes.extend(('modify', datetime.fromisoformat(attempt['at']))
                          for attempt in action.get('amendments', ()))
        ages = [(kind, (at - sent).total_seconds()) for kind, sent in writes]
        if any(age < 0 for _, age in ages):
            raise BrokerWriteThrottled('Broker write time is earlier than a recorded attempt')
        if (sum(age < 1 for _, age in ages) >= 9
                or sum(kind == operation and age < 60 for kind, age in ages) >= 500
                or sum(kind == operation and age < 3600 for kind, age in ages) >= 1000):
            raise BrokerWriteThrottled('Shared account broker write limit reached')

    def amend_live_stop(
        self, modification: AngelLimitModification, intent_id: str, price: Decimal, *, at: datetime,
        account_view: Callable[[datetime], BrokerAccountView | None], request_refresh: Callable[[], None],
    ) -> PlacementResult:
        """Journal one price change on the exact released protective LIMIT."""
        aware(at)
        price = decimal_value(price, 'amended stop limit', positive=True)
        with self._entry_submission_lock:
            self.ensure_open()
            if (self._state['run_profile'] != 'STREAM_LIVE' or self.fault
                    or not isinstance(modification, AngelLimitModification)
                    or modification.account_id != self._state['account_id']):
                raise JournalError('A writable live account journal and its Angel One adapter are required')
            state = self.state
            action = state['orders'].get(intent_id)
            if (action is None or action['phase'] != 'ACKNOWLEDGED'
                    or action['request']['kind'] != OrderKind.STOP_LIMIT.value):
                raise JournalError('A journaled working protective stop is required')
            if 'replacement' in action:
                raise JournalError('Protective replacement owns this order')
            attempts = action.setdefault('amendments', [])
            current, pending = _stop_prices(action)
            if pending is not None:
                raise JournalError('An earlier stop amendment is unresolved')
            if attempts:
                last = attempts[-1]
                if (at - datetime.fromisoformat(last['at'])).total_seconds() < 1.05:
                    raise BrokerWriteThrottled('Stop amendment pacing interval has not elapsed')
                if any(prior['phase'] == 'REJECTED' and Decimal(prior['to']) == price
                       and Decimal(prior['from']) == current for prior in attempts):
                    raise JournalError('This stop price change was already rejected against the current limit')
            request = action['request']
            contract = request['contract']
            if price >= current or price % Decimal(contract['tick_size']):
                raise JournalError('A stop amendment must lower the limit on the contract tick grid')
            view = account_view(at)
            if (not isinstance(view, BrokerAccountView) or view.account_id != request['account_id']
                    or view.as_of > at or view.as_of.astimezone(IST).date() != at.astimezone(IST).date()
                    or datetime.fromisoformat(request['created_at']).astimezone(IST).date()
                    != at.astimezone(IST).date() or view.trade_reconciliation_blocker()):
                raise JournalError('A current reconciled broker account view is required')
            order_id = action.get('triggered_order_id', action['order_id'])
            order = next((row for row in view.orders if row.order_id == order_id), None)
            if (order is None or not _released_stop_limit_matches(action, order)
                    or order.status not in {'OPEN', 'PARTIALLY FILLED', 'PARTIALLY EXECUTED'}
                    or order.updated_at is None or order.updated_at > view.as_of
                    or order.filled_quantity is None or not 0 <= order.filled_quantity < order.quantity
                    or (order.order_tag is not None and (
                        not isinstance(order.order_tag, str) or not order.order_tag.isascii()
                        or not order.order_tag.isprintable() or len(order.order_tag) >= 20))):
                raise JournalError('Broker has not verified the working released LIMIT')
            position = next((row for row in view.positions
                             if (row.symbol, row.token, row.exchange, row.product)
                             == (order.symbol, order.token, order.exchange, order.product)), None)
            if (position is None or position.net_quantity != order.quantity - order.filled_quantity
                    or any(not row.terminal and row.order_id not in (order_id, action['order_id'])
                           for row in view.orders)
                    or any(other['phase'] != 'TERMINAL' for key, other in state['orders'].items()
                           if key != intent_id)
                    or any(not cancel['resolved'] for key, cancel in state['cancellations'].items()
                           if key != action['order_id'])):
                raise JournalError('Released order does not cover the exact available broker-confirmed long')
            self._check_broker_write_budget(at, 'modify')
            sequence = len(attempts)
            attempts.append({'order_id': order_id, 'at': at.isoformat(), 'from': format(current, 'f'),
                             'to': format(price, 'f'), 'phase': 'PENDING', 'outcome': None, 'error_code': None})
            self._save(state, required=True)

        logger.info('[BSL REPRICE] event=dispatch intent=%s order=%s from=%s to=%s total=%d remaining=%d',
                    intent_id, order_id, current, price, order.quantity, position.net_quantity)
        result = modification.modify(order, price)
        with self._entry_submission_lock:
            state = self.state
            attempt = state['orders'][intent_id]['amendments'][sequence]
            attempt.update(outcome=result.outcome.value, error_code=result.error_code)
            self._save(state)
        logger.info('[BSL REPRICE] event=result intent=%s order=%s outcome=%s error_code=%s',
                    intent_id, order_id, result.outcome.value, result.error_code)
        try:
            request_refresh()
        except Exception:
            logger.warning('[BSL REPRICE] could not queue the broker account refresh')
        return result

    def observe_stop_amendments(self, view: BrokerAccountView) -> None:
        """Resolve prices from newer broker evidence, including a lost acknowledgement."""
        with self._entry_submission_lock:
            self.ensure_open()
            if self._state['run_profile'] != 'STREAM_LIVE' or view.account_id != self._state['account_id']:
                raise JournalError('Broker account view does not match the live journal')
            state = self.state
            rows = {order.order_id: order for order in view.orders}
            resolved = []
            for action in state['orders'].values():
                attempts = action.get('amendments')
                if not attempts:
                    continue
                attempt = attempts[-1]
                if attempt['phase'] != 'PENDING':
                    continue
                sent = datetime.fromisoformat(attempt['at'])
                row = rows.get(attempt['order_id'])
                if (view.as_of <= sent or view.as_of.astimezone(IST).date() != sent.astimezone(IST).date()
                        or row is None or row.terminal or not _released_stop_limit_matches(action, row)):
                    continue
                if (row.limit_price == Decimal(attempt['to']) and row.updated_at is not None
                        and sent.replace(microsecond=0) <= row.updated_at <= view.as_of):
                    attempt['phase'] = 'APPLIED'
                elif row.limit_price == Decimal(attempt['from']) and attempt['outcome'] == 'REJECTED':
                    attempt['phase'] = 'REJECTED'
                else:
                    continue
                resolved.append((attempt, row.limit_price))
            if resolved:
                previous = self._state
                try:
                    self._save(state, required=True)
                except JournalError:
                    self._state = previous
                    raise
                for attempt, price in resolved:
                    logger.info('[BSL REPRICE] event=broker_price order=%s phase=%s limit=%s',
                                attempt['order_id'], attempt['phase'], price)

    def _record_placement_result(self, intent_id: str, result: PlacementResult) -> PlacementResult:
        if result.outcome in (PlacementOutcome.NOT_SENT, PlacementOutcome.SUBMISSION_UNKNOWN):
            return result

        with self._entry_submission_lock:
            state = self.state
            action = state['orders'][intent_id]
            if result.outcome == PlacementOutcome.ACKNOWLEDGED:
                if self._order_id_in_use(result.order_id, result.unique_order_id):
                    return PlacementResult(
                        PlacementOutcome.SUBMISSION_UNKNOWN,
                        reason='Broker acknowledgement reused a recorded order identifier',
                    )
                action.update(order_id=result.order_id, phase='ACKNOWLEDGED')
                if result.unique_order_id is not None:
                    action['unique_order_id'] = result.unique_order_id
            else:
                action.update(phase='TERMINAL', placement_rejection={
                    'error_code': result.error_code, 'reason': result.reason,
                })
            # A post-send disk failure latches a journal fault. The last
            # committed UNKNOWN record still blocks a restart from sending.
            self._save(state)
        return result

    def _order_id_in_use(self, order_id: str, unique_order_id: str | None) -> bool:
        return any(
            action['order_id'] == order_id
            or action.get('triggered_order_id') == order_id
            or (unique_order_id is not None and action.get('unique_order_id') == unique_order_id)
            for action in self._state['orders'].values()
        )

    def recover_live_entry(self, view: BrokerAccountView) -> str | None:
        """Link a pending BUY from an accepted SmartAPI snapshot, or report its blocker."""
        return self._recover_live_order(view, Side.BUY)

    def recover_live_exit(self, view: BrokerAccountView) -> str | None:
        """Link a pending SELL from an accepted SmartAPI snapshot, or report its blocker."""
        return self._recover_live_order(view, Side.SELL)

    def _recover_live_order(self, view: BrokerAccountView, side: Side) -> str | None:
        with self._entry_submission_lock:
            self.ensure_open()
            if (self._state['run_profile'] != 'STREAM_LIVE'
                    or not isinstance(view, BrokerAccountView) or view.account_id != self._state['account_id']):
                raise JournalError('Broker account view does not match the live journal')
            pending = next((
                (intent_id, action) for intent_id, action in self._state['orders'].items()
                if action['phase'] == 'UNKNOWN' and action['request']['side'] == side.value
            ), None)
            if pending is None:
                return None
            intent_id, action = pending
            prefix = f'{side.value} submission unresolved: '
            if self._live_placement_in_flight == intent_id:
                return prefix + 'placement response pending'
            if 'submitted_at' not in action:
                return prefix + 'no saved broker correlation tag'
            request = action['request']
            submitted_at = datetime.fromisoformat(action['submitted_at'])
            if (view.as_of < submitted_at
                    or view.as_of.astimezone(IST).date() != submitted_at.astimezone(IST).date()):
                return prefix + 'broker snapshot does not cover the submission'

            matches = [order for order in view.orders if order.order_tag == request['tag']]
            if not matches:
                return prefix + 'awaiting the broker order tag'
            if len(matches) != 1:
                return prefix + 'duplicate broker order tag'
            order = matches[0]
            contract = request['contract']
            stop = request['kind'] == OrderKind.STOP_LIMIT.value
            if (parse_angel_order_id(order.order_id) is None or order.updated_at is None
                    or not submitted_at.replace(microsecond=0) <= order.updated_at <= view.as_of
                    or order.updated_at.astimezone(IST).date() != submitted_at.astimezone(IST).date()
                    or (order.symbol, order.token, order.exchange, order.product, order.side,
                        order.quantity, order.kind, order.variety, order.validity)
                    != (contract['symbol'], contract['token'], contract['exchange'], request['product'], side.value,
                        request['quantity'], request['kind'], 'STOPLOSS' if stop else 'NORMAL', request['validity'])
                    or (stop and (order.parent_order_id is not None
                                 or order.limit_price != Decimal(request['limit_price'])
                                 or order.trigger_price != Decimal(request['trigger_price'])))
                    or self._order_id_in_use(order.order_id, order.unique_order_id)):
                return prefix + 'broker order details could not verify the saved intent'

            state = self.state
            action = state['orders'][intent_id]
            action.update(order_id=order.order_id, phase='ACKNOWLEDGED')
            if order.unique_order_id is not None:
                action['unique_order_id'] = order.unique_order_id
            previous = self._state
            try:
                self._save(state, required=True)
            except JournalError:
                # The resolver may only use an identity after a successful commit.
                self._state = previous
                raise
            logger.info('[BROKER RECOVERY] Linked %s intent=%s order=%s', side.value, intent_id, order.order_id)
            return None

    def observe_stop_children(self, view: BrokerAccountView) -> None:
        """Record broker parent-child identity before exposing child fills to the resolver."""
        with self._entry_submission_lock:
            self.ensure_open()
            if self._state['run_profile'] != 'STREAM_LIVE' or view.account_id != self._state['account_id']:
                raise JournalError('Broker account view does not match the journal')
            state = self.state
            for action in state['orders'].values():
                request = action['request']
                parent_id = action['order_id']
                if request['kind'] != OrderKind.STOP_LIMIT.value or parent_id is None:
                    continue
                children = [order for order in view.orders if order.parent_order_id == parent_id]
                if not children:
                    continue
                if len(children) != 1:
                    raise JournalError('Broker stop has conflicting triggered orders')
                child = children[0]
                existing = action.get('triggered_order_id')
                contract = request['contract']
                parent = next((order for order in view.orders if order.order_id == parent_id), None)
                sent_at = datetime.fromisoformat(action.get('submitted_at', request['created_at']))
                if ((existing is not None and child.order_id != existing)
                        or (existing is None and action['phase'] != 'ACKNOWLEDGED')
                        or parse_angel_order_id(child.order_id) is None
                        or (existing is None and self._order_id_in_use(child.order_id, child.unique_order_id))
                        or child.updated_at is None
                        or not sent_at.replace(microsecond=0) <= child.updated_at <= view.as_of
                        or sent_at.astimezone(IST).date() != view.as_of.astimezone(IST).date()
                        or parent is None or parent.status not in {'TRIGGERED', 'COMPLETE', 'COMPLETED'}
                        or parent.filled_quantity != 0
                        or (child.symbol, child.token, child.exchange, child.product, child.side,
                            child.quantity, child.kind, child.validity)
                        != (contract['symbol'], contract['token'], contract['exchange'], request['product'], 'SELL',
                            request['quantity'], 'LIMIT', request['validity'])
                        or child.limit_price is None or child.limit_price not in _stop_prices(action)):
                    raise JournalError('Broker could not verify the triggered stop child')
                action['triggered_order_id'] = child.order_id
            if state != self._state:
                previous = self._state
                try:
                    self._save(state, required=True)
                except JournalError:
                    self._state = previous
                    raise

    def submit(self, gateway, request: OrderRequest, *, before_send=None) -> OrderObservation:
        self.ensure_open()
        if request.account_id != self._state['account_id']:
            raise JournalError('Request belongs to a different account')
        orders = gateway.orders()
        self.observe_orders(orders)
        if request.intent_id in self._state['orders']:
            raise JournalError('This intent was already recorded; automatic resend is forbidden')
        if request.side == Side.BUY and self.entry_block_reason():
            raise JournalError(self.entry_block_reason())
        if any(order.working for order in orders):
            raise JournalError('Provider still reports an unresolved order')
        if any(action['phase'] != 'TERMINAL' and action['request']['side'] == 'SELL'
               for action in self._state['orders'].values()):
            raise JournalError('An earlier exit submission remains unresolved')
        # Current account observations establish exposure. Journal request
        # quantities never populate provider positions or available funds.
        account = gateway.account(request.created_at)
        if account.account_id != request.account_id or account.observed_at != request.created_at:
            raise JournalError('A current provider account observation is required')
        if request.side == Side.BUY and account.positions:
            raise JournalError('Provider reports an occupied position slot')
        if request.side == Side.SELL and not any(
            position.contract == request.contract and position.quantity >= request.quantity
            for position in account.positions
        ):
            raise JournalError('Exit exceeds the provider-confirmed long position')
        self._record_submission(request)
        # The engine can distinguish a pre-send journal refusal from a call
        # that may have reached the provider. The durable claim is already saved.
        if before_send is not None:
            before_send()
        order = gateway.submit(request)
        self.observe_order(order)
        return order

    def _record_submission(self, request: OrderRequest, *, submitted_at: datetime | None = None) -> None:
        state = self.state
        state['orders'][request.intent_id] = {
            'request': request_record(request), 'order_id': None, 'phase': 'UNKNOWN',
        }
        if submitted_at is not None:
            state['orders'][request.intent_id]['submitted_at'] = submitted_at.astimezone(timezone.utc).isoformat()
        if request.side == Side.BUY:
            state['entry_claim'] = request.intent_id
        # Live placements require durability for either side. Preserve the
        # existing paper behavior for provider-confirmed risk reduction.
        self._save(state, required=request.side == Side.BUY or submitted_at is not None)

    def cancel(self, gateway, order_id: str, at: datetime):
        self.ensure_open()
        aware(at)
        identifier(order_id, 'order_id')
        self.observe_orders(gateway.orders())
        if order_id in self._state['cancellations']:
            return gateway.get_order(order_id)
        state = self.state
        state['cancellations'][order_id] = {'at': at.isoformat(), 'resolved': False}
        self._save(state)
        outcome = gateway.cancel(order_id, at)
        self.observe_order(outcome)
        return outcome

    def cancel_live_entry(
        self,
        cancellation: AngelBuyCancellation,
        *,
        at: datetime,
        account_view: Callable[[datetime], BrokerAccountView | None],
        request_refresh: Callable[[], None],
    ) -> CancellationResult | None:
        """Cancel the journal's exact working BUY once, then await broker settlement."""
        return self._cancel_live_order(
            cancellation, self._state['entry_claim'], side=Side.BUY, at=at,
            account_view=account_view, request_refresh=request_refresh,
        )

    def cancel_live_target_order(
        self,
        cancellation: AngelOrderCancellation,
        intent_id: str,
        *,
        target: int,
        at: datetime,
        account_view: Callable[[datetime], BrokerAccountView | None],
        request_refresh: Callable[[], None],
    ) -> CancellationResult | None:
        """Cancel a pre-trigger stop or the LIMIT target during a target handoff."""
        action = self._state['orders'].get(intent_id)
        if (target not in (1, 2) or action is None or
                (f'tp{target}_handoff' not in action and action['request']['reason'] != f'Take Profit {target}')):
            raise JournalError('The order is outside the target handoff')
        return self._cancel_live_order(
            cancellation, intent_id, side=Side.SELL, at=at,
            account_view=account_view, request_refresh=request_refresh, target=target,
        )

    def begin_stop_replacement(
        self, stop_intent_id: str, replacement_intent_id: str, view: BrokerAccountView, *, at: datetime,
    ) -> None:
        """Record a replacement after confirmed modify refusal and unchanged working order."""
        aware(at)
        identifier(replacement_intent_id, 'protective replacement intent')
        with self._entry_submission_lock:
            self.ensure_open()
            state = self.state
            action = state['orders'].get(stop_intent_id)
            if (state['run_profile'] != 'STREAM_LIVE' or state['flatten'] is None
                    or action is None or action['phase'] != 'ACKNOWLEDGED'
                    or action['request']['kind'] != OrderKind.STOP_LIMIT.value
                    or 'replacement' in action or replacement_intent_id in state['orders']
                    or any(item.get('replacement', {}).get('intent_id') == replacement_intent_id
                           for item in state['orders'].values())):
                raise JournalError('A new protective replacement requires its exact working stop and unused intent')
            attempts = action.get('amendments')
            if not attempts or attempts[-1]['phase'] != 'REJECTED':
                raise JournalError('The broker must first close out the rejected amendment')
            last = attempts[-1]
            order_id = last['order_id']
            row = next((order for order in view.orders if order.order_id == order_id), None)
            if (view.account_id != state['account_id'] or view.as_of > at
                    or view.as_of.astimezone(IST).date() != at.astimezone(IST).date()
                    or view.as_of <= datetime.fromisoformat(last['at'])
                    or view.trade_reconciliation_blocker() or order_id in state['cancellations']
                    or row is None or not _released_stop_limit_matches(action, row)
                    or row.status not in {'OPEN', 'PARTIALLY FILLED', 'PARTIALLY EXECUTED'}
                    or row.filled_quantity is None or not 0 <= row.filled_quantity < row.quantity
                    or any(not order.terminal and order.order_id not in (order_id, action['order_id'])
                           for order in view.orders)
                    or any(item['phase'] != 'TERMINAL' for key, item in state['orders'].items()
                           if key != stop_intent_id)):
                raise JournalError('A reconciled working protective LIMIT is required for replacement')
            action['replacement'] = {
                'intent_id': replacement_intent_id, 'order_id': order_id, 'at': at.isoformat(), 'settled_at': None,
            }
            self._save(state, required=True)
            logger.info('[BSL REPLACE] event=planned old_order=%s replacement_intent=%s modify_error=%s',
                        order_id, replacement_intent_id, last['error_code'])

    def cancel_live_released_stop(
        self, cancellation: AngelOrderCancellation, intent_id: str, *, at: datetime,
        account_view: Callable[[datetime], BrokerAccountView | None], request_refresh: Callable[[], None],
    ) -> CancellationResult | None:
        return self._cancel_live_order(
            cancellation, intent_id, side=Side.SELL, at=at, account_view=account_view,
            request_refresh=request_refresh, replace_stop=True,
        )

    def _cancel_live_order(
        self, cancellation, intent_id, *, side, at, account_view, request_refresh, target=None, replace_stop=False,
    ) -> CancellationResult | None:
        aware(at)
        with self._entry_submission_lock:
            self.ensure_open()
            if (self._state['run_profile'] != 'STREAM_LIVE'
                    or not isinstance(cancellation, AngelOrderCancellation)
                    or cancellation.account_id != self._state['account_id']):
                raise JournalError('An Angel One cancellation adapter for the live account is required')
            entry = self._state['orders'].get(intent_id)
            if (entry is None or entry['phase'] != 'ACKNOWLEDGED'
                    or ('triggered_order_id' in entry and not replace_stop) or entry['request']['side'] != side.value):
                return None
            plan = entry.get('replacement')
            if replace_stop and plan is None:
                raise JournalError('Released stop cancellation requires a durable replacement plan')
            order_id = plan['order_id'] if replace_stop else entry['order_id']
            if order_id in self._state['cancellations']:
                return None
            request = entry['request']
            view = account_view(at)
            if (not isinstance(view, BrokerAccountView) or view.account_id != request['account_id']
                    or view.as_of > at or view.as_of.astimezone(IST).date() != at.astimezone(IST).date()):
                return None
            created_at = datetime.fromisoformat(request['created_at'])
            if (view.as_of < datetime.fromisoformat(entry.get('submitted_at', request['created_at']))
                    or created_at.astimezone(IST).date() != at.astimezone(IST).date()):
                return None
            order = next((row for row in view.orders if row.order_id == order_id), None)
            contract = request['contract']
            unique_order_id = entry.get('unique_order_id') if order_id == entry['order_id'] else None
            stop = not replace_stop and side is Side.SELL and request['kind'] == OrderKind.STOP_LIMIT.value
            variety = 'STOPLOSS' if stop else 'NORMAL'
            eligible = {'TRIGGER PENDING'} if stop else {
                'OPEN', 'PENDING', 'OPEN PENDING', 'PARTIALLY FILLED', 'PARTIALLY EXECUTED',
            }
            if (order is None or parse_angel_order_id(order_id) is None
                    or order.status not in eligible
                    or order.filled_quantity is None or not 0 <= order.filled_quantity < request['quantity']
                    or request['product'] != 'INTRADAY' or request['validity'] != 'DAY'
                    or (unique_order_id is not None and order.unique_order_id not in (None, unique_order_id))):
                return None
            if replace_stop:
                if (not _released_stop_limit_matches(entry, order)
                        or order.status not in {'OPEN', 'PARTIALLY FILLED', 'PARTIALLY EXECUTED'}):
                    return None
            elif (request['kind'] != (OrderKind.STOP_LIMIT if stop else OrderKind.LIMIT).value
                  or (order.symbol, order.token, order.exchange, order.product, order.side,
                      order.quantity, order.kind, order.variety)
                  != (contract['symbol'], contract['token'], 'NFO', request['product'], side.value,
                      request['quantity'], request['kind'], variety)
                  or (stop and (order.filled_quantity != 0
                                or order.trigger_price != Decimal(request['trigger_price'])
                                or order.limit_price != Decimal(request['limit_price'])))):
                return None

            self._check_broker_write_budget(at, 'cancel')
            state = self.state
            state['cancellations'][order_id] = {
                'at': at.isoformat(), 'resolved': False, 'outcome': CancellationOutcome.UNKNOWN.value,
            }
            self._save(state, required=True)

        if target is not None:
            logger.info('[TP%d HANDOFF] event=cancel_dispatch intent=%s order=%s variety=%s at=%s',
                        target, intent_id, order_id, variety, at.isoformat())
        if replace_stop:
            logger.info('[BSL REPLACE] event=cancel_dispatch old_order=%s variety=%s at=%s',
                        order_id, variety, at.isoformat())
        result = cancellation.cancel_order(
            order_id, variety=variety, unique_order_id=unique_order_id or order.unique_order_id,
        )
        if result.outcome is not CancellationOutcome.UNKNOWN:
            with self._entry_submission_lock:
                state = self.state
                saved = state['cancellations'][order_id]
                saved['outcome'] = result.outcome.value
                if result.error_code is not None:
                    saved['error_code'] = result.error_code
                self._save(state)
        if target is not None:
            logger.info('[TP%d HANDOFF] event=cancel_result intent=%s order=%s outcome=%s error_code=%s',
                        target, intent_id, order_id, result.outcome.value, result.error_code)
        if replace_stop:
            logger.info('[BSL REPLACE] event=cancel_result old_order=%s outcome=%s error_code=%s',
                        order_id, result.outcome.value, result.error_code)
        if result.outcome is not CancellationOutcome.ACKNOWLEDGED:
            logger.warning('[BROKER CANCEL] order=%s outcome=%s error_code=%s',
                           order_id, result.outcome.value, result.error_code)
        try:
            request_refresh()
        except Exception:
            logger.warning('[BROKER CANCEL] could not queue the broker account refresh')
        return result

    def begin_tp2_handoff(self, stop_intent_id: str, handoff_id: str, at: datetime, working_seconds: int) -> None:
        self.begin_target_handoff(stop_intent_id, handoff_id, at, working_seconds, target=2)

    def begin_target_handoff(
        self, stop_intent_id: str, handoff_id: str, at: datetime, working_seconds: int,
        *, target: int, tp1_quantity: int | None = None,
    ) -> None:
        """Persist target authorization before giving up a working stop."""
        aware(at)
        identifier(handoff_id, 'target handoff ID')
        if target not in (1, 2):
            raise ValueError('Target handoff must be TP1 or TP2')
        if type(working_seconds) is not int or working_seconds <= 0:
            raise ValueError('TP2 working seconds must be a positive integer')
        try:
            at + timedelta(seconds=working_seconds)
        except OverflowError as exc:
            raise ValueError('Invalid TP2 working window') from exc
        with self._entry_submission_lock:
            self.ensure_open()
            state = self.state
            stop = state['orders'].get(stop_intent_id)
            if (state['run_profile'] != 'STREAM_LIVE' or stop is None or stop['phase'] != 'ACKNOWLEDGED'
                    or stop['request']['kind'] != OrderKind.STOP_LIMIT.value
                    or {'tp1_handoff', 'tp2_handoff'} & set(stop)
                    or any(action.get(key, {}).get('id') == handoff_id
                           for action in state['orders'].values() for key in ('tp1_handoff', 'tp2_handoff'))
                    or any(f'{handoff_id}/{leg}' in state['orders'] for leg in ('target', 'restore', 'protect'))):
                raise JournalError('A new target handoff requires its exact working stop and unused identity')
            if target == 1:
                entry = state['orders'].get(state['entry_claim'])
                if (entry is None or entry['phase'] != 'TERMINAL' or type(tp1_quantity) is not int
                        or not 0 < tp1_quantity <= entry['request']['quantity']
                        or tp1_quantity % entry['request']['contract']['lot_size']
                        or entry.get('tp1_quantity', tp1_quantity) != tp1_quantity):
                    raise JournalError('TP1 requires a valid and unchanged original allocation')
                if 'tp1_quantity' not in entry and any(
                    action['request']['reason'] == 'Take Profit 1' and action['order_id'] is not None
                    for action in state['orders'].values()
                ):
                    raise JournalError('Existing TP1 orders need reconciliation before starting a handoff plan')
                entry['tp1_quantity'] = tp1_quantity
            stop[f'tp{target}_handoff'] = {
                'id': handoff_id, 'started_at': at.isoformat(), 'working_seconds': working_seconds,
                'deadline': None, 'decision': 'TARGET',
            }
            self._save(state, required=True)
            logger.info('[TP%d HANDOFF] event=authorized handoff=%s stop_intent=%s stop_order=%s at=%s '
                        'working_seconds=%d planned=%s',
                        target, handoff_id, stop_intent_id, stop['order_id'], at.isoformat(), working_seconds, tp1_quantity)

    def update_target_handoff(self, stop_intent_id: str, *, target, decision=None, deadline=None, reason=None) -> None:
        with self._entry_submission_lock:
            self.ensure_open()
            state = self.state
            handoff = state['orders'][stop_intent_id][f'tp{target}_handoff']
            if decision is not None:
                if decision not in ('RESTORE', 'PROTECT') or handoff['decision'] == 'PROTECT' and decision != 'PROTECT':
                    raise JournalError('TP2 handoff cannot leave the protective exit')
                handoff['decision'] = decision
            if deadline is not None:
                aware(deadline)
                if handoff['deadline'] is not None or deadline <= datetime.fromisoformat(handoff['started_at']):
                    raise JournalError('TP2 working deadline cannot be reset')
                handoff['deadline'] = deadline.isoformat()
            if state != self._state:
                self._save(state, required=True)
                logger.info('[TP%d HANDOFF] event=decision handoff=%s stop_intent=%s decision=%s reason=%s deadline=%s',
                            target, handoff['id'], stop_intent_id, handoff['decision'], reason, handoff['deadline'])

    def request_flatten(self, reason: str, at: datetime) -> None:
        aware(at)
        if self._state['flatten'] is None:
            state = self.state
            state['flatten'] = {'reason': str(reason or 'Flatten'), 'at': at.isoformat()}
            self._save(state)

    def save_daily_risk(self, risk: dict | None, *, required: bool = False) -> None:
        if risk is None:
            return
        # Persist capital/warning/allowance transitions. Tick-by-tick P&L alone
        # does not touch the filesystem.
        fields = ('trading_date', 'starting_capital', 'percent', 'original_limit',
                  'extensions', 'warning', 'paused', 'reason')
        previous = self._state['daily_risk']
        if previous is None or any(previous[field] != risk[field] for field in fields):
            state = self.state
            state['daily_risk'] = deepcopy(risk)
            self._save(state, required=required)

    def blockers(self) -> tuple[str, ...]:
        reasons = [self.fault] if self.fault else []
        for intent, action in self._state['orders'].items():
            if action['phase'] != 'TERMINAL':
                reasons.append(f'Journal order outcome unresolved: {intent}')
            attempts = action.get('amendments')
            if attempts and attempts[-1]['phase'] == 'PENDING':
                reasons.append(f'Journal stop amendment unresolved: {intent}')
        for order_id, action in self._state['cancellations'].items():
            if not action['resolved']:
                reasons.append(f'Journal cancellation outcome unresolved: {order_id}')
        return tuple(reasons)

    def clear_flatten(self) -> None:
        # Caller must first pass the engine's shared broker/provider completion
        # check, which also checks exposure and outstanding orders.
        if self.blockers():
            raise JournalError('Resolve journal outcomes before completing flatten')
        if self._state['flatten'] is not None:
            state = self.state
            state['flatten'] = None
            self._save(state, required=True)

    def close(self) -> None:
        if not self._closed:
            self._lock.close()
            self._closed = True

    def __enter__(self):
        self.ensure_open()
        return self

    def __exit__(self, *args):
        self.close()
