"""Calculate realized points consistently across result workbooks."""

from collections import defaultdict
from math import isfinite


def calculate_position_points(trades, open_positions=None):
    """Sum each closed position's P&L divided by its total entry quantity.

    A position may have multiple exit legs. Its complete closed quantity is
    the entry quantity, so each position contributes once irrespective of lot
    size. Gross P&L is before charges and net P&L includes charges. Return
    unavailable values when a position with an exit leg remains open or its
    trade data cannot support a reliable calculation.
    """
    positions = defaultdict(lambda: [0.0, 0.0, 0.0])
    open_positions = open_positions or {}
    for trade in trades:
        position_id = getattr(trade, "position_id", None)
        identity = position_id or getattr(trade, "entry_decision_id", None)
        if not identity:
            return None, None
        if position_id in open_positions:
            return None, None
        try:
            quantity = float(trade.quantity)
            gross_pnl = float(trade.gross_pnl)
            net_pnl = float(trade.net_pnl)
        except (AttributeError, TypeError, ValueError, OverflowError):
            return None, None
        if quantity <= 0 or not all(isfinite(value) for value in (quantity, gross_pnl, net_pnl)):
            return None, None
        totals = positions[identity]
        totals[0] += quantity
        totals[1] += gross_pnl
        totals[2] += net_pnl

    gross_points = sum(gross / quantity for quantity, gross, _ in positions.values())
    net_points = sum(net / quantity for quantity, _, net in positions.values())
    return gross_points, net_points
