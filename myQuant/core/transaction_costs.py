"""NSE intraday option costs shared by paper settlement and live risk estimates.

Rates are frozen percentage points. Aggregate premium per executed broker
order before applying brokerage. Never round individual fills or fee lines.
"""
from decimal import Decimal
from typing import Mapping, TypeVar

CHARGE_KEYS = (
    'commission_percent', 'commission_per_trade', 'stt_percent',
    'exchange_charges_percent', 'sebi_charges_percent', 'ipft_percent',
    'stamp_duty_percent', 'gst_percent',
)
_Money = TypeVar('_Money', float, Decimal)


def decimal_rates(risk: Mapping) -> dict[str, Decimal]:
    rates = {}
    for key in CHARGE_KEYS:
        value = risk.get(key)
        if (type(value) not in (int, float) or not 0 <= value < float('inf')
                or (key.endswith('_percent') and value > 100)):
            raise ValueError(f"risk.{key} must be a finite nonnegative number"
                             + (" up to 100 percentage points" if key.endswith('_percent') else " in INR"))
        rates[key] = Decimal(str(value))
    return rates


def order_costs(turnover: _Money, rates: Mapping[str, _Money], *, is_buy: bool) -> dict[str, _Money]:
    """One executed order, with turnover equal to the sum of fill price × quantity."""
    if turnover < 0:
        raise ValueError('Option turnover cannot be negative')
    zero = turnover * 0
    commission = max(rates['commission_per_trade'],
                     turnover * (rates['commission_percent'] / 100)) if turnover else zero
    stt = zero if is_buy else turnover * (rates['stt_percent'] / 100)
    stamp = turnover * (rates['stamp_duty_percent'] / 100) if is_buy else zero
    exchange = turnover * (rates['exchange_charges_percent'] / 100)
    sebi = turnover * (rates['sebi_charges_percent'] / 100)
    ipft = turnover * (rates['ipft_percent'] / 100)
    taxable = commission + exchange + sebi + ipft
    gst = taxable * (rates['gst_percent'] / 100)
    return {
        'commission': commission, 'stt': stt, 'stamp_duty': stamp,
        'exchange_charges': exchange, 'sebi_charges': sebi, 'ipft': ipft,
        'gst': gst, 'total_costs': taxable + gst + stt + stamp, 'turnover': turnover,
    }


def round_trip_cost(quantity: int, entry: Decimal, adverse_exit: Decimal,
                    rates: Mapping[str, Decimal]) -> Decimal:
    """Budget for one BUY and one adverse SELL. Extra executed orders cost extra."""
    buy = order_costs(entry * quantity, rates, is_buy=True)
    sell = order_costs(max(Decimal(0), adverse_exit) * quantity, rates, is_buy=False)
    return buy['total_costs'] + sell['total_costs']


def affordable_lots(upper: int, lot_size: int, entry: Decimal, adverse_exit: Decimal,
                    rates: Mapping[str, Decimal], *, cash: Decimal | None = None,
                    risk_budget: Decimal | None = None) -> int:
    """Apply fees once per order, never once per lot. Fees grow with quantity."""
    def fits(lots: int) -> bool:
        quantity = lots * lot_size
        fees = round_trip_cost(quantity, entry, adverse_exit, rates)
        return ((cash is None or entry * quantity + fees <= cash)
                and (risk_budget is None or (entry - adverse_exit) * quantity + fees <= risk_budget))

    if risk_budget is not None and entry > adverse_exit:
        upper = min(upper, int(risk_budget // ((entry - adverse_exit) * lot_size)))
    if upper <= 0 or fits(upper):
        return max(0, upper)
    # A fixed brokerage minimum makes simple division by a per-lot cost incorrect.
    low, high = 0, upper
    while low + 1 < high:
        mid = (low + high) // 2
        if fits(mid):
            low = mid
        else:
            high = mid
    return low
