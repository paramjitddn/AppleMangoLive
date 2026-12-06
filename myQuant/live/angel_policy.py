"""Narrow order eligibility. No broker login, market-price invention, or IO."""
from datetime import date, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from myQuant.live.execution_contract import OrderKind, OrderRequest, Side
from myQuant.utils.trading_scope import is_nifty_symbol


IST = ZoneInfo('Asia/Kolkata')


def validate_stop_limit_gap(trigger: Decimal, limit: Decimal) -> None:
    maximum_gap = Decimal('10') if trigger <= 50 else trigger * Decimal('0.20')
    if trigger - limit > maximum_gap:
        raise ValueError('Stop trigger-to-limit gap exceeds the NFO options range')

def nifty_close(at, expiry):
    """Published normal sessions; exceptional sessions/calendar are a later gate."""
    if at.date() < date(2026, 12, 7):
        return time(15, 40)
    return time(15, 30) if expiry == at.date() else time(15, 45)


def validate_order(request: OrderRequest):
    if not isinstance(request, OrderRequest):
        raise ValueError('Expected an OrderRequest')
    contract = request.contract
    if (contract.underlying != 'NIFTY' or contract.exchange != 'NFO'
            or contract.instrument_type != 'OPTIDX'
            or not is_nifty_symbol(contract.symbol)
            or contract.symbol == 'NIFTY'
            or not contract.symbol.endswith(('CE', 'PE'))):
        raise ValueError('Only selected NFO NIFTY CE/PE options are supported')
    if request.product != 'INTRADAY' or request.validity != 'DAY':
        raise ValueError('Only INTRADAY product and DAY validity are enabled')
    if request.quantity % contract.lot_size:
        raise ValueError('Quantity must be a whole number of contract lots')
    if request.quantity > contract.freeze_quantity:
        raise ValueError('Quantity exceeds the supplied contract freeze limit; slicing is disabled')
    if not request.tag.isascii() or (request.tag and not request.tag.isprintable()) or len(request.tag) >= 20:
        raise ValueError('Angel One order tags must have fewer than 20 ASCII characters')
    if request.kind == OrderKind.STOP_MARKET:
        raise ValueError('STOPLOSS_MARKET is not eligible for NSE options')
    if request.kind == OrderKind.MARKET:
        raise ValueError('MARKET requires MPP modelling; this capability remains disabled')
    for price in (request.limit_price, request.trigger_price):
        if price is not None and price % contract.tick_size != Decimal(0):
            raise ValueError('Price must align with the contract tick size')
    if request.kind == OrderKind.STOP_LIMIT:
        if request.side != Side.SELL:
            raise ValueError('Stop entry orders are outside the enabled long-entry workflow')
        if request.limit_price > request.trigger_price:
            raise ValueError('Sell stop limit must be at or below its trigger')
    local = request.created_at.astimezone(IST)
    if local.date() > contract.expiry:
        raise ValueError('Selected option has expired')
    if local.weekday() >= 5:
        raise ValueError('Weekend sessions require explicit calendar support')
    if not time(9, 15) <= local.time() < nifty_close(local, contract.expiry):
        raise ValueError('Order outside the normal NFO session; AMO is disabled')
    if request.side == Side.BUY and local.time() >= time(15, 20):
        raise ValueError('New intraday entries blocked at the published broker cutoff')
