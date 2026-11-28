"""Order-state arithmetic for confirmed executions; no strategy or broker IO."""
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from myQuant.live.execution_contract import Fill, OrderObservation, OrderStatus, aware, integer


class ExecutionReconciliationRequired(ValueError):
    """An observation contradicts known state; reconcile rather than guess."""


def advance_order_with_execution(
    order: OrderObservation, execution: Fill, observed_at: datetime,
    *, cancelled_at: datetime | None = None,
) -> OrderObservation:
    """Apply one *new* execution to an immutable order observation.

    The owner must deduplicate (order_id, fill_id) before calling. Execution time
    and receipt time are distinct. A delayed pre-cancellation fill consumes
    released quantity without resurrecting a cancelled order's outstanding leg.
    This function does not post account cash, positions, fees, or protection.
    """
    if not isinstance(order, OrderObservation) or not isinstance(execution, Fill):
        raise ValueError('Expected an order observation and confirmed Fill')
    aware(observed_at)
    request = order.request
    if (execution.order_id != order.order_id
            or execution.account_id != request.account_id
            or execution.contract != request.contract or execution.side != request.side):
        raise ExecutionReconciliationRequired('Execution identity does not match its order')
    if execution.executed_at < request.created_at or observed_at < execution.executed_at:
        raise ExecutionReconciliationRequired('Execution/receipt time contradicts its request')
    if observed_at < order.observed_at:
        raise ExecutionReconciliationRequired('Execution receipt predates current order observation')
    if order.status in (OrderStatus.REJECTED, OrderStatus.FILLED):
        raise ExecutionReconciliationRequired('A terminal order cannot accept another new execution')
    final_quantity = order.cancel_confirmed_filled_quantity
    if order.status == OrderStatus.CANCELLED or final_quantity is not None:
        if cancelled_at is None:
            raise ExecutionReconciliationRequired('Original cancellation time is required')
        aware(cancelled_at)
        if not request.created_at <= cancelled_at <= order.observed_at:
            raise ExecutionReconciliationRequired('Cancellation time contradicts its order')
        if execution.executed_at > cancelled_at:
            raise ExecutionReconciliationRequired('Execution occurred after confirmed cancellation')
    quantity = order.filled_quantity + execution.quantity
    if quantity > request.quantity:
        raise ExecutionReconciliationRequired('Cumulative executions exceed the requested quantity')
    if final_quantity is not None and quantity > final_quantity:
        raise ExecutionReconciliationRequired('Executions exceed the cancellation-confirmed final quantity')
    prior_notional = (order.average_price or Decimal(0)) * order.filled_quantity
    average = (prior_notional + execution.price * execution.quantity) / quantity
    if quantity == request.quantity:
        status, remaining, released = OrderStatus.FILLED, 0, 0
    elif order.status == OrderStatus.CANCELLED or (final_quantity is not None and quantity == final_quantity):
        status, remaining, released = OrderStatus.CANCELLED, 0, request.quantity - quantity
    else:
        status, remaining, released = OrderStatus.PARTIALLY_FILLED, request.quantity - quantity, 0
    return replace(order, status=status, filled_quantity=quantity,
                   remaining_quantity=remaining, released_quantity=released,
                   average_price=average, observed_at=observed_at,
                   cancel_requested=order.cancel_requested if remaining else False)


def confirm_order_cancellation(
    order: OrderObservation, observed_at: datetime, *, filled_quantity: int,
) -> OrderObservation:
    """Hold reservations until the confirmed final execution count is posted."""
    aware(observed_at)
    integer(filled_quantity, 'cancellation filled_quantity')
    if not order.filled_quantity <= filled_quantity <= order.request.quantity:
        raise ExecutionReconciliationRequired('Cancellation final quantity contradicts executions')
    if order.cancel_confirmed_filled_quantity is not None:
        if order.cancel_confirmed_filled_quantity != filled_quantity:
            raise ExecutionReconciliationRequired('Cancellation confirmation changed its final quantity')
        return order
    if not order.working:
        if filled_quantity != order.filled_quantity:
            raise ExecutionReconciliationRequired('Cancellation contradicts the terminal executed quantity')
        return order
    if not order.cancel_requested:
        raise ValueError('Cancellation must be requested before confirmation')
    if observed_at < order.observed_at:
        raise ExecutionReconciliationRequired('Cancellation receipt predates the order observation')
    pending = filled_quantity > order.filled_quantity
    status = (order.status if pending else OrderStatus.FILLED
              if filled_quantity == order.request.quantity else OrderStatus.CANCELLED)
    return replace(order, status=status, observed_at=observed_at,
                   remaining_quantity=order.remaining_quantity if pending else 0,
                   released_quantity=0 if pending else order.request.quantity - filled_quantity,
                   cancel_requested=pending, cancel_confirmed_filled_quantity=filled_quantity)
