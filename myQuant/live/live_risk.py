"""Broker-backed intraday valuation and BUY admission for offline live-execution tests."""
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_FLOOR
import logging

from myQuant.core.transaction_costs import affordable_lots, decimal_rates, order_costs, round_trip_cost
from myQuant.live.angel_policy import IST
from myQuant.live.execution_contract import OptionContract, Side, aware, decimal_value
from myQuant.live.execution_journal import JournalError
from myQuant.live.profiles.stream_live import BrokerAccountView
from myQuant.live.runtime_composition import CapitalObservation
from myQuant.live.stop_repricing import BrokerSellQuote

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LiveEntryBudget:
    remaining_daily_risk: Decimal
    per_trade_risk: Decimal | None
    round_trip_charge_estimate: Decimal
    risk_per_lot: Decimal
    max_quantity: int


class LiveRisk:
    """Use accepted broker evidence and the existing durable daily risk policy."""

    def __init__(self, trader, contract: OptionContract):
        self.trader = trader
        self.contract = contract
        self.manager = trader.position_manager
        self.journal = trader.intent_journal
        self.config = trader.config
        self.risk = self.manager.daily_risk
        self.charge_rates = decimal_rates(self.config['risk'])
        self.day = None
        self.last_logged = None

    def _fresh(self, observed, at, age_config):
        aware(observed)
        age = (at - observed).total_seconds()
        return (observed.astimezone(IST).date() == at.astimezone(IST).date()
                and 0 <= age <= float(self.config['feed_health'][age_config]))

    def _available_cash(self, capital, at):
        if (not isinstance(capital, CapitalObservation)
                or not self._fresh(capital.as_of, at, 'max_margin_staleness_sec')):
            raise ValueError('Current broker available cash is required')
        return decimal_value(capital.available_capital, 'broker available cash')

    def _confirmed_valuation(self, view, state, mark, at):
        if (not isinstance(view, BrokerAccountView) or view.account_id != state['account_id']
                or not self._fresh(view.as_of, at, 'max_reconciliation_staleness_sec')):
            raise ValueError('Current broker account observation is required')

        identity = (self.contract.symbol, self.contract.token, self.contract.exchange)
        known = {
            action.get('triggered_order_id', action['order_id']): action['request']
            for action in state['orders'].values() if action['order_id'] is not None
        }
        orders = {order.order_id: order for order in view.orders}
        if any(order_id not in orders or orders[order_id].filled_quantity is None
               or orders[order_id].filled_quantity > record['quantity']
               for order_id, record in known.items()):
            raise ValueError('The broker order book is missing a valid journaled order')
        broker_fills = {}
        for trade in view.trades:
            if trade.exchange != 'NFO' or trade.product != 'INTRADAY':
                continue
            token = trade.token or orders[trade.order_id].token
            if ((trade.symbol, token, trade.exchange) != identity
                    or known.get(trade.order_id, {}).get('side') != trade.side.value):
                raise ValueError('Intraday broker fills are outside the selected journaled contract')
            if (trade.executed_at > view.as_of
                    or trade.executed_at.astimezone(IST).date() != self.day):
                raise ValueError('Broker fills must belong to the current trading day')
            broker_fills[(trade.order_id, trade.fill_id)] = (trade.side, trade.quantity, trade.price, trade.executed_at)

        executions = self.manager.confirmed_executions
        if any(fill.account_id != view.account_id or fill.contract != self.contract
               for fill in executions):
            raise ValueError('Confirmed executions do not match the selected account and contract')
        applied = {(fill.order_id, fill.fill_id): (fill.side, fill.quantity, fill.price, fill.executed_at)
                   for fill in executions if fill.executed_at.astimezone(IST).date() == self.day}
        if applied != broker_fills:
            raise ValueError('Wait for the journaled executions to reconcile with broker fills')

        exposure = [position for position in view.positions if position.net_quantity]
        local = [position for position in self.manager.positions.values() if position.current_quantity]
        open_pnl = Decimal(0)
        if exposure or local:
            if len(exposure) != 1 or len(local) != 1:
                raise ValueError('One reconciled broker long position is required for live valuation')
            broker, position = exposure[0], local[0]
            quantity = broker.net_quantity
            if ((broker.symbol, broker.token, broker.exchange) != identity or broker.product != 'INTRADAY'
                    or not position.execution_managed or position.confirmed_average_price is None
                    or not 0 < quantity == position.current_quantity):
                raise ValueError('Broker exposure and confirmed position cost basis need reconciliation')
            if (not isinstance(mark, BrokerSellQuote) or (mark.symbol, mark.token, mark.exchange) != identity
                    or not self._fresh(mark.as_of, at, 'live_bid_max_age_sec')
                    or type(mark.bid_quantity) is not int or mark.bid_quantity < quantity):
                raise ValueError('A current broker bid covering the remaining position is required')
            if any(fill.side is Side.BUY and fill.executed_at > mark.as_of for fill in executions):
                raise ValueError('The broker bid predates the confirmed BUY fills')
            bid = decimal_value(mark.bid_price, 'live risk bid', positive=True)
            if bid % self.contract.tick_size:
                raise ValueError('Live risk bid is off the contract tick')
            open_pnl = (bid - position.confirmed_average_price) * quantity

        realized = self.manager.confirmed_realized_gross_pnl_on(at)
        # Use only the reconciled, deduplicated broker fills. A partial order
        # incurs one brokerage fee, even after restart or another partial fill.
        turnover = {}
        for (order_id, _), (side, quantity, price, _) in broker_fills.items():
            key = (order_id, side)
            turnover[key] = turnover.get(key, Decimal(0)) + price * quantity
        estimated_charges = sum((
            order_costs(premium, self.charge_rates, is_buy=side is Side.BUY)['total_costs']
            for (_, side), premium in turnover.items()
        ), Decimal(0))
        return realized, min(open_pnl, Decimal(0)), estimated_charges

    def _publish(self, *, blocker=None, valuation=None):
        status = self.risk.snapshot()
        status['valuation_trusted'] = valuation is not None
        status['blocker'] = blocker
        if valuation is None:
            status['remaining'] = None
        else:
            realized, open_loss, charges = valuation
            status.update(realized_gross_pnl=float(realized), open_loss=float(-open_loss),
                          estimated_charges=float(charges.quantize(Decimal('0.01'))))
        self.manager.daily_risk_status = status
        key = (self.day, status.get('warning'), status.get('paused'), status.get('authorized_limit'), blocker)
        if key != self.last_logged:
            (logger.warning if blocker or status.get('warning') else logger.info)('[LIVE RISK] %s', status)
            self.last_logged = key
        return status

    def refresh(self, *, at: datetime, capital: CapitalObservation | None,
                mark: BrokerSellQuote | None = None):
        aware(at)
        return self._refresh(self.trader.broker_account_view(at), at, capital, mark)

    def _refresh(self, view, at, capital, mark):
        aware(at)
        self.journal.ensure_open()
        state = self.journal.state
        day = at.astimezone(IST).date()
        try:
            if state['run_profile'] != 'STREAM_LIVE' or self.journal.fault:
                raise JournalError(self.journal.fault or 'Live valuation requires the live journal')
            if view is None:
                raise ValueError(self.trader.broker_account_status(at).blocker or 'Current broker account observation is required')
            if self.day != day:
                self.risk.state = None
                saved = state['daily_risk']
                if saved is not None and saved['trading_date'] == day.isoformat():
                    self.risk.restore(saved, day)
                self.day = day
            valuation = self._confirmed_valuation(view, state, mark, at)
            if self.risk.state is None:
                if state['orders'] or state['entry_claim'] is not None or view.trades:
                    raise ValueError('The original daily capital is missing after order activity')
                reasons = view.completion_blockers()
                if reasons:
                    raise ValueError(reasons[0])
                opening = self._available_cash(capital, at)
                zones = self.manager.zones
                if zones and zones["live_ordinary_capital"]:
                    opening = min(opening, Decimal(str(zones["live_ordinary_capital"])))
                self.risk.start(day, opening)
            realized, open_loss, charges = valuation
            assessed = (realized + open_loss - charges).quantize(Decimal('0.01'), rounding=ROUND_FLOOR)
            self.risk.assess(float(assessed), 0, trusted=True)
            self.journal.save_daily_risk(self.risk.state, required=True)
        except (ArithmeticError, ValueError, JournalError) as exc:
            return self._publish(blocker=str(exc))
        return self._publish(valuation=valuation)

    def authorize_allowance(self, amount, request_id, day, *, at, capital=None, mark=None):
        """Record an explicit monetary extension against a reconciled valuation."""
        status = self.refresh(at=at, capital=capital, mark=mark)
        if not status['valuation_trusted']:
            raise JournalError(status['blocker'])
        if self.manager.risk_recovery_blocked or day != at.astimezone(IST).date().isoformat():
            raise JournalError('Resolve recovery and confirm the current trading date first')
        original = deepcopy(self.risk.state)
        if self.risk.extend(amount, request_id, day, at):
            try:
                self.journal.save_daily_risk(self.risk.state, required=True)
            except JournalError as exc:
                self.risk.restore(original, self.day)
                self._publish(blocker=str(exc))
                raise
            logger.warning('[LIVE DAILY ALLOWANCE] date=%s request_id=%s amount=%s authorized_limit=%s warning=%s',
                           day, request_id, amount, self.risk.limit, self.risk.state['warning'])
        return self.refresh(at=at, capital=capital, mark=mark)

    def entry_budget(self, *, at, capital, entry_price, adverse_exit_price, sizing_zone="B"):
        aware(at)
        view = self.trader.broker_account_view(at)
        return self._entry_budget(view, at, capital, entry_price, adverse_exit_price, sizing_zone)

    def _entry_budget(self, view, at, capital, entry_price, adverse_exit_price, sizing_zone="B"):
        status = self._refresh(view, at, capital, None)
        if not status['valuation_trusted'] or status['paused']:
            raise JournalError(status['blocker'] or status['reason'])
        reasons = view.completion_blockers()
        if reasons:
            raise JournalError(reasons[0])
        if self.manager.risk_recovery_blocked or getattr(self.trader, '_recovery_needs_operator', False):
            raise JournalError('Resolve and acknowledge recovery before a new BUY')

        cash = self._available_cash(capital, at)
        entry = decimal_value(entry_price, 'BUY limit', positive=True)
        exit_price = decimal_value(adverse_exit_price, 'modeled adverse exit', positive=True)
        if entry <= exit_price or entry % self.contract.tick_size or exit_price % self.contract.tick_size:
            raise ValueError('Live sizing requires tick-aligned prices and an adverse exit below the BUY limit')
        percent = decimal_value(self.config['risk']['risk_per_trade_percent'], 'per-trade risk percent')
        per_trade = cash * percent / 100 if percent else None
        if self.manager.zones and percent:
            per_trade = min(cash, Decimal(str(status["starting_capital"]))) * percent / 100
        daily = Decimal(str(status['remaining']))
        risk_money = daily if per_trade is None else min(daily, per_trade)
        lot_size = self.contract.lot_size
        risk_per_lot = (entry - exit_price) * lot_size
        lots = self.contract.freeze_quantity // lot_size
        if self.manager.max_lots_enabled and self.manager.max_lots > 0:
            lots = min(lots, self.manager.max_lots)
        if self.manager.max_lots_cap_on_loss_enabled and status['assessed_pnl'] < 0:
            lots = min(lots, self.manager.max_lots_on_loss)
        filled_buys = {fill.order_id for fill in self.manager.confirmed_executions
                       if fill.side is Side.BUY and fill.executed_at.astimezone(IST).date() == self.day}
        if self.journal.allow_second_entry and len(filled_buys) >= self.config['risk']['max_positions_per_day']:
            raise JournalError('Session trade count limit reached')
        if not filled_buys:
            lots = min(lots, self.manager.first_trade_lots)
        if self.manager.zones:
            # The live sell limit already includes its gap. Never add it twice.
            ceiling = self.manager.zone_entry_size(entry, None, at, sizing_zone,
                lot_size=lot_size, available=cash, adverse=exit_price,
                upper=lots, first=not filled_buys)
            lots = ceiling["zone_lots"]
        else:
            lots = affordable_lots(lots, lot_size, entry, exit_price, self.charge_rates,
                                   cash=cash, risk_budget=risk_money)
        # A blocked budget still shows the cost of the smallest possible order.
        charges = round_trip_cost(max(1, lots) * lot_size, entry, exit_price, self.charge_rates)
        return LiveEntryBudget(daily, per_trade, charges, risk_per_lot, lots * lot_size)

    def submit_entry(self, placement, request, *, at, capital, adverse_exit_price, request_refresh,
                     initial_protection=None, sizing_zone="B"):
        """Enforce the live budget inside the journal's pre-send BUY reservation."""
        if request.contract != self.contract:
            raise JournalError('The BUY does not match the contract used for live risk')

        def check_risk(view):
            budget = self._entry_budget(view, at, capital, request.limit_price, adverse_exit_price, sizing_zone)
            if request.quantity > budget.max_quantity:
                logger.warning('[LIVE BUY BLOCKED] requested=%s budget=%s', request.quantity, budget)
                raise JournalError('BUY quantity exceeds the live risk or funding budget')

        return self.journal.submit_live_entry(
            placement, request, at=at, account_view=self.trader.broker_account_view,
            request_refresh=request_refresh, check_risk=check_risk, initial_protection=initial_protection,
        )
