"""Explicit same-order BUY price amendments through the offline resolver."""
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from myQuant.core.events import EntryDecision, TradingSignal
from myQuant.core.position_manager import PAPER_CHARGE_KEYS, paper_order_costs
from myQuant.live.execution_contract import Fill, OrderStatus, Side
from myQuant.live.execution_journal import IntentJournal
from myQuant.live.runtime_composition import PRODUCTION_FACTORIES, build_runtime_components
from myQuant.live.trader import LiveTrader, RawTickEngineEvent
from myQuant.tests.test_decision_lifecycle import START
from myQuant.tests.test_execution_contract import contract
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, validate_and_freeze_config


class PaperBuyAmendmentTests(unittest.TestCase):
    def run_case(self, scenario, *, ceiling_points=None, expected_amendments=None):
        delayed = scenario in ('timeout-accepted', 'timeout-rejected', 'veto-during-amendment')
        proposal = Decimal({'unaffordable': '1000', 'off-grid': '200.51',
                            'earlier-fill': '199.50'}.get(scenario, '200.50'))
        prices = {21: 200.50, 22: 200.50, 23: 200.50, 24: 200.50, 25: 200}
        if delayed or scenario == 'no-provider-outcome':
            prices[22] = prices[23] = 200  # Would fill at the original limit.
        if scenario == 'earlier-fill':
            prices[23] = 199.50
        if scenario == 'already-partial':
            prices[21] = 200
        if scenario == 'ceiling-exact':
            prices = dict.fromkeys(range(21, 31), 200.50)
            prices.update({21: 200.55, 23: 200.55})
        if scenario == 'earlier-entry':
            prices = dict.fromkeys(range(21, 31), 200.35)
            prices[24] = 199.95
        if scenario == 'above-ceiling':
            prices = dict.fromkeys(range(21, 31), 200.55)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ticks = root / 'ticks.csv'
            ticks.write_text('timestamp,price,volume\n' + ''.join(
                f'{(START + timedelta(seconds=i)).isoformat()},{prices.get(i, 200)},0\n'
                for i in range(31)), encoding='utf-8')
            cfg = create_config_from_defaults(RunProfile.FILE_PAPER)
            cfg['instrument'].update(symbol='DataFile', instrument_type='NIFTY')
            cfg['data_source']['filepath'] = str(ticks)
            cfg['risk']['first_trade_lots'] = 2
            cfg['performance']['instrumentation_enabled'] = False
            frozen = validate_and_freeze_config(cfg)
            components = build_runtime_components(frozen, PRODUCTION_FACTORIES)
            components.source.file_simulator.tick_delay = 0
            journal = IntentJournal(root / 'journal', account_id='PAPER', run_profile='FILE_PAPER',
                                    authorization_id='paper-amendment')
            snapshots, fill_attempts = {}, []
            step = 0

            def liquidity(order, price, at):
                if order.request.side == Side.SELL:
                    return order.remaining_quantity
                fill_attempts.append(step)
                if step == 20:
                    return 65 if scenario == 'already-partial' else 0
                return order.remaining_quantity

            def amend_price(order, tick):
                return proposal  # The test supplies the price. The engine checks eligibility.

            trader = LiveTrader(frozen, components, paper_round_trip_contract=contract(),
                                paper_fill_quantity=liquidity,
                                paper_buy_amend_price=amend_price if ceiling_points is None else None,
                                paper_buy_amend_ceiling_points=ceiling_points, intent_journal=journal)
            trader.skip_excel_export = True
            strategy, provider = trader.strategy, trader.executor
            process_event, amend = trader._process_engine_event, provider.amend_buy_limit

            def evaluate(tick, *, entry_health, working_entry=None):
                if step == 20:
                    strategy._pending_decision = EntryDecision(
                        True, 2, 12.0, 'STANDARD', 'Paper amendment test', {'entry_decision_id': 'test-buy'})
                    strategy._stage_entry_analysis(
                        timestamp=tick.exchange_ts, price=tick.price,
                        updated_tick=tick.to_strategy_mapping(), decision=strategy._pending_decision)
                    return TradingSignal(action='BUY', price=tick.price, reason='Paper amendment test',
                        metadata={'health_snapshot_sequence': entry_health.snapshot_sequence,
                                  'connection_generation': entry_health.connection_generation})
                if working_entry is not None:
                    blocked = ((scenario == 'veto-before-amendment' and step == 21)
                               or (scenario in ('veto-during-amendment', 'no-provider-outcome') and step == 23))
                    working_entry.allowed = not blocked
                    working_entry.reason = 'AVOID_RULE_BLOCK' if blocked else 'ALLOW'
                if step == 27 and trader.active_position_id:
                    return TradingSignal(action='CLOSE', price=tick.price, reason='Test exit')
                return None

            def amendment(order_id, price, at):
                if scenario == 'no-provider-outcome':
                    raise TimeoutError('No amendment response or order update')
                result = amend(order_id, price, at, outcome_unknown=delayed)
                if delayed:
                    raise TimeoutError('Response lost after the provider recorded the request')
                return result

            def process(event):
                nonlocal step
                if not isinstance(event, RawTickEngineEvent):
                    return process_event(event)
                at = event.raw_tick['exchange_timestamp']
                step = int((at - START).total_seconds())
                if step == 22 and scenario in ('veto-during-amendment', 'earlier-fill'):
                    buy = provider.orders()[0]
                    executed_at = at if scenario == 'veto-during-amendment' else at - timedelta(seconds=1.5)
                    fill = Fill('racing-buy', buy.order_id, 'PAPER', buy.request.contract,
                                Side.BUY, 65, Decimal('200.00'), executed_at)
                    provider.apply_execution(fill, observed_at=at)
                    provider.apply_execution(fill, observed_at=at)
                    trader.notify_paper_entry_observation(buy.request.intent_id, buy)
                if step == 24 and scenario in ('timeout-accepted', 'timeout-rejected'):
                    accepted = scenario == 'timeout-accepted'
                    provider.resolve_buy_limit_amendment(provider.orders()[0].order_id, at,
                        accepted=accepted, reason='' if accepted else 'Amendment declined')
                process_event(event)
                if step >= 20:
                    order = provider.orders()[0]
                    position = trader.position_manager.positions.get(trader.active_position_id)
                    snapshots[step] = (order, provider.funds(), 0 if position is None else position.current_quantity,
                                       trader._paper_working is not None)

            with patch.object(strategy, 'get_entry_readiness', return_value=(True, ())), \
                 patch.object(strategy, 'evaluate_tick', side_effect=evaluate), \
                 patch.object(trader, '_process_engine_event', side_effect=process), \
                 patch.object(provider, 'submit', wraps=provider.submit) as submissions, \
                 patch.object(provider, 'amend_buy_limit', side_effect=amendment) as amendments, \
                 patch('socket.socket.connect', side_effect=AssertionError('Paper test must stay offline')):
                trader.start()
                self.assertEqual(sum(c.args[0].side == Side.BUY for c in submissions.call_args_list), 1)
                if expected_amendments is None:
                    expected_amendments = int(scenario not in ('veto-before-amendment', 'already-partial'))
                self.assertEqual(amendments.call_count, expected_amendments)
            self.assertEqual(trader.finalization_errors, [])
            self.assertEqual(trader.completion_blockers, ())
            self.assertFalse(trader.position_manager.positions)
            self.assertEqual(len([o for o in provider.orders() if o.request.side == Side.BUY]), 1)
            claim = journal.state['entry_claim']
            self.assertEqual(claim, snapshots[20][0].request.intent_id)
            self.assertEqual(Decimal(journal.state['orders'][claim]['request']['limit_price']), Decimal('200'))
            self.assertEqual(journal.state['orders'][claim]['phase'], 'TERMINAL')
            rates = {key: Decimal(str(cfg['risk'][key])) for key in PAPER_CHARGE_KEYS}
            return snapshots, fill_attempts, [fill for fill in provider.fills() if fill.side == Side.BUY], rates

    def test_confirmed_amendment_preserves_order_and_updates_reservation(self):
        states, attempts, fills, rates = self.run_case('accepted')
        original, original_funds, _, _ = states[20]
        changed, reserved, quantity, pending = states[21]
        self.assertEqual(changed.order_id, original.order_id)
        self.assertEqual(changed.request, original.request)
        self.assertEqual(changed.active_limit_price, Decimal('200.50'))
        self.assertEqual(changed.status, OrderStatus.OPEN)
        self.assertEqual((quantity, pending), (0, True))
        self.assertEqual(reserved.cash, original_funds.cash)
        self.assertEqual(reserved.charges_paid, original_funds.charges_paid)
        old_cost = paper_order_costs(Decimal('26000'), rates, is_buy=True)['total_costs']
        new_cost = paper_order_costs(Decimal('26065'), rates, is_buy=True)['total_costs']
        self.assertEqual(reserved.reserved - original_funds.reserved, Decimal('65') + new_cost - old_cost)
        self.assertEqual(attempts, [20, 22])
        self.assertEqual([(f.order_id, f.price, f.quantity) for f in fills],
                         [(original.order_id, Decimal('200.50'), 130)])

    def test_amendment_rejections_keep_the_confirmed_limit_and_reservation(self):
        for scenario, reason in (('unaffordable', 'Insufficient simulated funds'), ('off-grid', 'tick size')):
            with self.subTest(scenario=scenario):
                states, attempts, fills, _ = self.run_case(scenario)
                order, funds, quantity, _ = states[21]
                self.assertIs(order.paper_buy_amendment.accepted, False)
                self.assertIn(reason, order.paper_buy_amendment.reason)
                self.assertEqual(order.active_limit_price, Decimal('200'))
                self.assertEqual(funds, states[20][1])
                self.assertEqual(quantity, 0)
                self.assertEqual(attempts, [20, 25])
                self.assertEqual([f.price for f in fills], [Decimal('200')])

    def test_lost_response_waits_for_definitive_amendment_outcome(self):
        for accepted in (True, False):
            with self.subTest(accepted=accepted):
                states, attempts, fills, _ = self.run_case('timeout-accepted' if accepted else 'timeout-rejected')
                order, funds, quantity, pending = states[22]
                self.assertIsNone(order.paper_buy_amendment.accepted)
                self.assertEqual(order.active_limit_price, Decimal('200'))
                self.assertGreater(funds.reserved, states[20][1].reserved)
                self.assertEqual((quantity, pending), (0, True))
                self.assertEqual(states[23][2:], (0, True))
                self.assertIs(states[24][0].paper_buy_amendment.accepted, accepted)
                self.assertEqual(attempts, [20, 24 if accepted else 25])
                self.assertEqual([f.price for f in fills], [Decimal('200.50' if accepted else '200')])

    def test_veto_cancels_remainder_even_while_amendment_is_unresolved(self):
        states, attempts, fills, _ = self.run_case('veto-during-amendment')
        self.assertEqual(states[22][2:], (65, True))
        cancelled, funds, quantity, pending = states[23]
        self.assertEqual(cancelled.status, OrderStatus.CANCELLED)
        self.assertEqual(cancelled.released_quantity, 65)
        self.assertEqual((quantity, pending, funds.reserved), (65, False, Decimal(0)))
        self.assertEqual(attempts, [20])
        self.assertEqual([(f.fill_id, f.quantity) for f in fills], [('racing-buy', 65)])

        states, attempts, fills, _ = self.run_case('no-provider-outcome')
        self.assertIsNone(states[22][0].paper_buy_amendment)
        self.assertEqual(states[22][2:], (0, True))
        self.assertEqual(states[23][0].status, OrderStatus.CANCELLED)
        self.assertEqual(attempts, [20])
        self.assertEqual(fills, [])

    def test_delayed_fill_uses_the_limit_that_applied_when_it_executed(self):
        states, attempts, fills, _ = self.run_case('earlier-fill')
        self.assertEqual(states[21][0].active_limit_price, Decimal('199.50'))
        self.assertEqual(states[22][2:], (65, True))
        self.assertEqual(attempts, [20, 23])
        self.assertEqual([(f.price, f.quantity) for f in fills],
                         [(Decimal('200'), 65), (Decimal('199.50'), 65)])

    def test_amendment_requires_current_permission_and_zero_confirmed_fills(self):
        states, attempts, fills, _ = self.run_case('veto-before-amendment')
        self.assertEqual(states[21][0].status, OrderStatus.CANCELLED)
        self.assertEqual(attempts, [20])
        self.assertEqual(fills, [])

        states, attempts, fills, _ = self.run_case('already-partial')
        self.assertEqual(states[20][0].status, OrderStatus.PARTIALLY_FILLED)
        self.assertEqual(states[21][0].active_limit_price, Decimal('200'))
        self.assertEqual(attempts, [20, 21])
        self.assertEqual([f.quantity for f in fills], [65, 65])

    def test_replay_ceiling_recovers_an_entry_at_the_inclusive_boundary(self):
        _, _, baseline, _ = self.run_case(
            'ceiling-exact', ceiling_points=Decimal('0'), expected_amendments=0,
        )
        states, _, fills, _ = self.run_case(
            'ceiling-exact', ceiling_points=Decimal('0.50'), expected_amendments=1,
        )
        self.assertEqual(baseline, [])
        self.assertIsNone(states[21][0].paper_buy_amendment)  # One tick above the ceiling.
        amended = states[22][0]
        self.assertEqual(amended.paper_buy_amendment.effective_at, START + timedelta(seconds=22))
        self.assertEqual(amended.active_limit_price, Decimal('200.50'))
        self.assertEqual(states[22][2], 0)  # Amendment print is already past.
        self.assertEqual(states[23][2], 0)  # Subsequent quote is above the amended limit.
        self.assertEqual([(fill.order_id, fill.price, fill.quantity) for fill in fills],
                         [(amended.order_id, Decimal('200.50'), 130)])
        self.assertEqual(fills[0].executed_at - amended.paper_buy_amendment.effective_at, timedelta(seconds=2))
        self.assertEqual((fills[0].price - amended.request.limit_price) * fills[0].quantity, Decimal('65'))

    def test_replay_ceiling_can_buy_earlier_at_a_higher_premium(self):
        _, _, baseline, _ = self.run_case(
            'earlier-entry', ceiling_points=Decimal('0'), expected_amendments=0,
        )
        states, _, fills, _ = self.run_case(
            'earlier-entry', ceiling_points=Decimal('0.50'), expected_amendments=1,
        )
        self.assertEqual(len(baseline), 1)
        self.assertEqual(len(fills), 1)
        self.assertEqual(states[21][0].active_limit_price, Decimal('200.35'))
        self.assertEqual((fills[0].price - baseline[0].price) * fills[0].quantity, Decimal('52'))
        self.assertEqual(baseline[0].executed_at - fills[0].executed_at, timedelta(seconds=2))
        self.assertEqual(fills[0].executed_at - states[21][0].observed_at, timedelta(seconds=1))

    def test_replay_ceiling_respects_price_and_entry_veto(self):
        for scenario in ('above-ceiling', 'veto-before-amendment'):
            with self.subTest(scenario=scenario):
                for ceiling in (Decimal('0'), Decimal('0.50')):
                    states, _, fills, _ = self.run_case(
                        scenario, ceiling_points=ceiling, expected_amendments=0,
                    )
                    self.assertEqual(fills, [])
                    self.assertEqual(states[21][0].status,
                                     OrderStatus.CANCELLED if scenario == 'veto-before-amendment' else OrderStatus.OPEN)
