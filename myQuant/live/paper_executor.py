"""Offline execution provider with explicit confirmed full/partial executions.

The simulator owns premium cash, reservations and configured paper charges.
It has no automatic LTP fills, market/MPP approximation, or broker connection.
"""
from dataclasses import replace
from datetime import datetime, time
from decimal import Decimal
from threading import RLock

from myQuant.core.transaction_costs import decimal_rates, order_costs
from myQuant.live.angel_policy import IST, nifty_close, validate_order
from myQuant.live.execution_contract import (
    AccountObservation, Fill, FundsObservation, OrderKind, OrderObservation,
    OrderRequest, OrderStatus, PaperBuyLimitAmendment, PositionObservation, Side,
    aware, decimal_value, identifier, integer,
)
from myQuant.live.execution_updates import (
    ExecutionReconciliationRequired, advance_order_with_execution, confirm_order_cancellation,
)
from myQuant.utils.trading_scope import trading_scope_errors


class PaperExecutor:
    def __init__(self, config, *, account_id='PAPER'):
        if config.get('run_profile') not in ('FILE_PAPER', 'STREAM_PAPER') or config.get('execution', {}).get('kind') != 'PAPER':
            raise ValueError('PaperExecutor requires an explicit paper run profile')
        errors = trading_scope_errors(config)
        if errors:
            raise ValueError('; '.join(errors))
        identifier(account_id, 'account_id')
        self.account_id = account_id
        self._cash = decimal_value(config['capital']['dummy_capital'], 'dummy_capital')
        zones = config["risk"].get("zone_sizing")
        if zones and zones["enabled"]:
            self._cash += Decimal(str(zones["special_reserve"]))
        self._charge_rates = decimal_rates(config['risk'])
        self._order_turnover: dict[str, Decimal] = {}
        self._charges_paid = Decimal(0)
        self._realized = Decimal(0)
        self._orders = {}
        self._intents = {}
        self._fills = []
        self._executions_by_id = {}
        self._execution_charges = {}
        self._cancelled_at_by_order = {}
        self._entry_by_order = {}
        self._position_entry_order_id = None
        self._reconciliation_required = False
        self._positions = {}
        self._last_mutation = None
        self._lock = RLock()

    def preflight(self):
        return None

    @property
    def reconciliation_required(self) -> bool:
        with self._lock:
            return self._reconciliation_required

    def _check_time(self, at):
        aware(at)
        if self._last_mutation is not None and at < self._last_mutation:
            raise ValueError('Simulation time cannot move backwards')

    def _order_charges(self, turnover: Decimal, side: Side) -> Decimal:
        if turnover == 0:
            return Decimal(0)
        return order_costs(turnover, self._charge_rates, is_buy=side == Side.BUY)['total_costs']

    def _reserved_cash(self) -> Decimal:
        reserved = Decimal(0)
        for order in self._orders.values():
            if order.working and order.request.side == Side.BUY:
                executed = self._order_turnover.get(order.order_id, Decimal(0))
                reserve_limit = order.active_limit_price
                amendment = order.paper_buy_amendment
                if amendment is not None and amendment.accepted is None:
                    reserve_limit = max(reserve_limit, amendment.price)
                outstanding = reserve_limit * order.remaining_quantity
                # Commission already paid on the filled part is not held again.
                reserved += outstanding + self._order_charges(executed + outstanding, Side.BUY)
                reserved -= self._order_charges(executed, Side.BUY)
        return reserved

    def _check_execution_time(self, request, at):
        local = at.astimezone(IST)
        if request.created_at.astimezone(IST).date() != local.date():
            raise ValueError('DAY orders cannot execute on a different trading date')
        if not time(9, 15) <= local.time() < nifty_close(local, request.contract.expiry):
            raise ValueError('Execution outside the normal NFO session')

    def submit(self, request: OrderRequest, *, outcome_unknown: bool = False) -> OrderObservation:
        if not isinstance(request, OrderRequest):
            raise ValueError('Expected an OrderRequest')
        if type(outcome_unknown) is not bool:
            raise ValueError('outcome_unknown must be a bool')
        with self._lock:
            if request.account_id != self.account_id:
                raise ValueError('Order belongs to a different simulated account')
            existing_id = self._intents.get(request.intent_id)
            if existing_id is not None:
                existing = self._orders[existing_id]
                if existing.request != request:
                    raise ValueError('intent_id was already used for a different request')
                return existing
            self._check_time(request.created_at)
            rejection = ''
            try:
                validate_order(request)
                if request.side == Side.BUY:
                    if self._reconciliation_required:
                        raise ValueError('Execution reconciliation is required before another entry')
                    if self._positions or any(order.working for order in self._orders.values()):
                        raise ValueError('Single-position slot is occupied')
                    premium = request.quantity * request.limit_price
                    required = premium + self._order_charges(premium, Side.BUY)
                    if required > self._cash - self._reserved_cash():
                        raise ValueError('Insufficient simulated funds')
                else:
                    position = self._positions.get(request.contract)
                    reserved_sell = sum(order.remaining_quantity for order in self._orders.values()
                                        if order.working and order.request.side == Side.SELL
                                        and order.request.contract == request.contract)
                    if position is None or request.quantity > position.quantity - reserved_sell:
                        raise ValueError('Sell exceeds unreserved long exposure; shorts are disabled')
            except ValueError as exc:
                rejection = str(exc)
            order_id = f'PAPER-{len(self._orders) + 1:06d}'
            status = (OrderStatus.REJECTED if rejection else
                      OrderStatus.SUBMISSION_UNKNOWN if outcome_unknown else
                      OrderStatus.TRIGGER_PENDING if request.kind == OrderKind.STOP_LIMIT else OrderStatus.OPEN)
            order = OrderObservation(order_id, request, status, 0,
                                     0 if rejection else request.quantity,
                                     request.quantity if rejection else 0,
                                     None, request.created_at, rejection)
            self._orders[order_id] = order
            self._intents[request.intent_id] = order_id
            if not rejection:
                self._entry_by_order[order_id] = (
                    order_id if request.side == Side.BUY else self._position_entry_order_id
                )
            self._last_mutation = request.created_at
            return order

    def get_order(self, order_id):
        with self._lock:
            return self._orders[order_id]

    def orders(self):
        with self._lock:
            return tuple(self._orders.values())

    def fills(self):
        with self._lock:
            return tuple(self._fills)

    def charge_for_fill(self, order_id: str, fill_id: str) -> Decimal:
        """Return the paper charge already posted for this exact execution.

        Delayed delivery must project settlement, not calculate or post it again.
        This simulator record is not a proposed source of live broker charges.
        """
        with self._lock:
            return self._execution_charges[(order_id, fill_id)]

    def resolve_submission(
        self, order_id: str, at: datetime, *, accepted: bool, reason: str = '',
    ) -> OrderObservation:
        """Scenario confirmation of existence or definitive rejection; no retry."""
        if type(accepted) is not bool or not isinstance(reason, str) or (not accepted and not reason.strip()):
            raise ValueError('Submission resolution requires accepted bool and a rejection reason')
        with self._lock:
            self._check_time(at)
            order = self._orders[order_id]
            if order.status != OrderStatus.SUBMISSION_UNKNOWN:
                if accepted and order.status != OrderStatus.REJECTED:
                    return order
                if not accepted and order.status == OrderStatus.REJECTED:
                    return order
                self._reconciliation_required = True
                raise ExecutionReconciliationRequired('Submission resolution contradicts known order facts')
            if not accepted and order.cancel_confirmed_filled_quantity is not None:
                self._reconciliation_required = True
                raise ExecutionReconciliationRequired('Rejected submission contradicts cancellation confirmation')
            status = (OrderStatus.REJECTED if not accepted else OrderStatus.TRIGGER_PENDING
                      if order.request.kind == OrderKind.STOP_LIMIT else OrderStatus.OPEN)
            resolved = replace(order, status=status, observed_at=at, reason=reason,
                               remaining_quantity=order.remaining_quantity if accepted else 0,
                               released_quantity=0 if accepted else order.request.quantity,
                               cancel_requested=order.cancel_requested if accepted else False)
            self._orders[order_id] = resolved
            self._last_mutation = at
            return resolved

    def amend_buy_limit(
        self, order_id: str, price: Decimal, at: datetime, *, outcome_unknown: bool = False,
    ) -> OrderObservation:
        """Accept one explicit price amendment on an unfilled paper BUY."""
        if type(outcome_unknown) is not bool:
            raise ValueError('outcome_unknown must be a bool')
        change = PaperBuyLimitAmendment(price)
        with self._lock:
            self._check_time(at)
            order = self._orders[order_id]
            if (order.status != OrderStatus.OPEN or order.cancel_requested
                    or order.request.side != Side.BUY or order.request.kind != OrderKind.LIMIT
                    or order.paper_buy_amendment is not None):
                raise ValueError('An amendment requires an open, unfilled BUY without another amendment')
            try:
                self._check_execution_time(order.request, at)
                validate_order(replace(order.request, limit_price=change.price))
                if self._reconciliation_required:
                    raise ValueError('Execution reconciliation is required before increasing entry exposure')
                premium = order.remaining_quantity * change.price
                if premium + self._order_charges(premium, Side.BUY) > self._cash:
                    raise ValueError('Insufficient simulated funds for amended limit')
            except ValueError as exc:
                change = replace(change, accepted=False, reason=str(exc))
            else:
                if not outcome_unknown:
                    change = replace(change, accepted=True, effective_at=at)
            updated = replace(order, observed_at=at, paper_buy_amendment=change)
            self._orders[order_id] = updated
            self._last_mutation = at
            return updated

    def resolve_buy_limit_amendment(
        self, order_id: str, at: datetime, *, accepted: bool, reason: str = '',
    ) -> OrderObservation:
        """Deliver a definitive simulator outcome for the original amendment."""
        if type(accepted) is not bool or not isinstance(reason, str) or (not accepted and not reason.strip()):
            raise ValueError('Amendment resolution requires acceptance or a rejection reason')
        with self._lock:
            self._check_time(at)
            order = self._orders[order_id]
            change = order.paper_buy_amendment
            if change is None:
                raise ValueError('No amendment to resolve')
            if not order.working or change.accepted is accepted:
                return order
            if change.accepted is not None:
                raise ExecutionReconciliationRequired('Amendment outcome contradicts its confirmation')
            change = replace(change, accepted=accepted, effective_at=at if accepted else None, reason=reason)
            updated = replace(order, observed_at=at, paper_buy_amendment=change)
            self._orders[order_id] = updated
            self._last_mutation = at
            return updated

    def cancel(self, order_id: str, at: datetime) -> OrderObservation:
        """Request cancellation. Keep all remaining reservations until confirmed."""
        with self._lock:
            self._check_time(at)
            order = self._orders[order_id]
            if not order.working or order.cancel_requested:
                return order
            pending = replace(order, cancel_requested=True, observed_at=at)
            self._orders[order_id] = pending
            self._last_mutation = at
            return pending

    def confirm_cancel(
        self, order_id: str, at: datetime, *, filled_quantity: int,
    ) -> OrderObservation:
        """Scenario cancel outcome, including its authoritative final fill count."""
        with self._lock:
            self._check_time(at)
            order = self._orders[order_id]
            try:
                confirmed = confirm_order_cancellation(order, at, filled_quantity=filled_quantity)
            except ExecutionReconciliationRequired:
                self._reconciliation_required = True
                raise
            if confirmed is order:
                return order
            self._orders[order_id] = confirmed
            self._cancelled_at_by_order[order_id] = at
            self._last_mutation = at
            return confirmed

    def reject_cancel(self, order_id: str, at: datetime, *, reason: str) -> OrderObservation:
        """A failed cancellation leaves the original order and reservation intact."""
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError('Cancellation rejection requires a reason')
        with self._lock:
            self._check_time(at)
            order = self._orders[order_id]
            if not order.working:
                return order
            if order.cancel_confirmed_filled_quantity is not None:
                self._reconciliation_required = True
                raise ExecutionReconciliationRequired('Cancellation rejection contradicts confirmation')
            if not order.cancel_requested:
                if order.reason == reason:
                    return order
                raise ValueError('No cancellation is pending')
            updated = replace(order, cancel_requested=False, reason=reason, observed_at=at)
            self._orders[order_id] = updated
            self._last_mutation = at
            return updated

    def trigger(self, order_id, observed_price, at):
        """Scenario driver: triggering never implies a fill, including on gaps."""
        with self._lock:
            self._check_time(at)
            order = self._orders[order_id]
            self._check_execution_time(order.request, at)
            price = decimal_value(observed_price, 'observed_price', positive=True)
            if order.status != OrderStatus.TRIGGER_PENDING or price > order.request.trigger_price:
                raise ValueError('Sell stop has not triggered')
            triggered = replace(order, status=OrderStatus.OPEN, observed_at=at)
            self._orders[order_id] = triggered
            self._last_mutation = at
            return triggered

    def fill(
        self, order_id: str, price: Decimal | float | str, at: datetime,
        *, quantity: int | None = None,
    ) -> OrderObservation:
        """Scenario driver: execute all outstanding quantity, or an explicit part.

        New calls represent new executions. To replay a previously delivered
        execution, use apply_execution with its original stable fill identity.
        """
        with self._lock:
            self._check_time(at)
            order = self._orders[order_id]
            if order.status not in (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED):
                raise ValueError('Only an open or partially filled, triggered order can fill')
            quantity = order.remaining_quantity if quantity is None else quantity
            integer(quantity, 'execution quantity', positive=True)
            if quantity > order.remaining_quantity:
                raise ValueError('Execution exceeds outstanding order quantity')
            sequence = 1 + sum(fill.order_id == order_id for fill in self._fills)
            while (order_id, f'{order_id}-F{sequence}') in self._executions_by_id:
                sequence += 1
            execution = Fill(f'{order_id}-F{sequence}', order_id, self.account_id,
                             order.request.contract, order.request.side, quantity, price, at)
            return self.apply_execution(execution, observed_at=at)

    def apply_execution(self, execution: Fill, *, observed_at: datetime) -> OrderObservation:
        """Post a confirmed execution once within this provider instance.

        Validate and prepare all changes before mutating orders, holdings or
        cash. Replays return the latest order without re-posting. Contradictory
        history raises a reconciliation error; it is never silently reordered.
        This is in-memory event deduplication, not durable live recovery.
        """
        with self._lock:
            try:
                return self._apply_execution(execution, observed_at=observed_at)
            except ExecutionReconciliationRequired:
                self._reconciliation_required = True
                raise

    def _apply_execution(self, execution: Fill, *, observed_at: datetime) -> OrderObservation:
        if not isinstance(execution, Fill):
            raise ValueError('Expected a confirmed Fill')
        aware(observed_at)
        if observed_at < execution.executed_at:
            raise ExecutionReconciliationRequired('Execution receipt precedes execution')
        with self._lock:
            key = (execution.order_id, execution.fill_id)
            previous = self._executions_by_id.get(key)
            if previous is not None:
                if previous != execution:
                    raise ExecutionReconciliationRequired('Execution identity reused with changed facts')
                return self._orders[execution.order_id]
            if self._last_mutation is not None and observed_at < self._last_mutation:
                raise ExecutionReconciliationRequired('Execution receipt predates provider state')
            self._check_time(observed_at)
            order = self._orders.get(execution.order_id)
            if order is None:
                raise ExecutionReconciliationRequired('Execution references an unknown order')
            updated = advance_order_with_execution(
                order, execution, observed_at,
                cancelled_at=self._cancelled_at_by_order.get(order.order_id),
            )
            request = order.request
            price, quantity = execution.price, execution.quantity
            if quantity % request.contract.lot_size:
                raise ValueError('Simulated execution quantity is not lot-aligned')
            if price % request.contract.tick_size:
                raise ValueError('Fill price is not tick-aligned')
            limit = order.limit_at(execution.executed_at)
            if ((request.side == Side.BUY and price > limit)
                    or (request.side == Side.SELL and price < limit)):
                raise ValueError('Fill violates the order limit')
            self._check_execution_time(request, execution.executed_at)
            entry_id = self._entry_by_order[order.order_id]
            if any(fill.side != execution.side and fill.executed_at > execution.executed_at
                   and self._entry_by_order[fill.order_id] == entry_id for fill in self._fills):
                raise ExecutionReconciliationRequired('Delayed execution would rewind trade cost basis')
            positions = dict(self._positions)
            position = positions.get(request.contract)
            turnover = price * quantity
            prior_turnover = self._order_turnover.get(order.order_id, Decimal(0))
            cumulative_turnover = prior_turnover + turnover
            # Apply only the increment in charges for this order, including
            # when the percentage commission overtakes the minimum.
            charge = (self._order_charges(cumulative_turnover, request.side)
                      - self._order_charges(prior_turnover, request.side))
            cash, realized = self._cash - charge, self._realized
            if request.side == Side.BUY:
                if ((positions and (position is None or self._position_entry_order_id != entry_id))
                        or any(other.working and other.request.side == Side.BUY
                               and other.order_id != order.order_id for other in self._orders.values())):
                    raise ExecutionReconciliationRequired('Execution conflicts with another entry lifecycle')
                prior_quantity = 0 if position is None else position.quantity
                prior_notional = Decimal(0) if position is None else position.quantity * position.average_price
                positions[request.contract] = PositionObservation(
                    request.contract, prior_quantity + quantity,
                    (prior_notional + price * quantity) / (prior_quantity + quantity))
                cash -= turnover
            else:
                if (position is None or self._position_entry_order_id != entry_id
                        or quantity > position.quantity):
                    raise ExecutionReconciliationRequired('Sell execution exceeds its original long exposure')
                realized += (price - position.average_price) * quantity
                cash += turnover
                remainder = position.quantity - quantity
                if remainder:
                    positions[request.contract] = replace(position, quantity=remainder)
                else:
                    del positions[request.contract]
            orders = {**self._orders, order.order_id: updated}
            # Cash is checked before admitting a buy. A confirmed reduction
            # still posts if its charges exceed the sale proceeds.
            reserved_sell = sum(other.remaining_quantity for other in orders.values()
                                if other.working and other.request.side == Side.SELL
                                and other.request.contract == request.contract)
            remaining_position = positions.get(request.contract)
            if reserved_sell > (0 if remaining_position is None else remaining_position.quantity):
                raise ExecutionReconciliationRequired('Execution conflicts with reserved exit quantity')
            self._positions, self._cash, self._realized = positions, cash, realized
            self._order_turnover[order.order_id] = cumulative_turnover
            self._charges_paid += charge
            self._position_entry_order_id = entry_id if positions else None
            self._orders[order.order_id] = updated
            self._fills.append(execution)
            self._executions_by_id[key] = execution
            self._execution_charges[key] = charge
            self._last_mutation = observed_at
            return updated

    def account(self, at: datetime) -> AccountObservation:
        with self._lock:
            self._check_time(at)
            return AccountObservation(self.account_id, at, tuple(self._positions.values()), self.funds())

    def funds(self) -> FundsObservation:
        with self._lock:
            return FundsObservation(self._cash, self._reserved_cash(), self._realized,
                                    charges_paid=self._charges_paid)
