"""Broker empty-response and cached-auth regressions from the read-only gate."""
from datetime import timedelta
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from myQuant.live.broker_adapter import BrokerAdapter
from myQuant.live.execution_contract import Side
from myQuant.live.login import SmartAPISessionManager
from myQuant.tests import test_runtime_smoke as runtime_cases


class BrokerReadContractTests(unittest.TestCase):
    def test_explicit_success_null_is_an_empty_book(self):
        for label in ('orders', 'positions', 'trades'):
            with self.subTest(label=label):
                self.assertEqual(BrokerAdapter._extract_broker_rows(
                    {'status': True, 'message': 'SUCCESS', 'errorcode': '', 'data': None}, label), ())

    def test_missing_or_ambiguous_data_is_never_flat(self):
        cases = (
            {'status': True, 'message': 'SUCCESS', 'errorcode': ''},
            {'status': True, 'data': None},
            {'status': False, 'message': 'SUCCESS', 'errorcode': '', 'data': None},
            {'status': True, 'message': 'SUCCESS', 'errorcode': 'AG8001', 'data': None},
            {'status': True, 'message': 'SUCCESS', 'errorcode': 'AG8001', 'data': []},
            {'status': True, 'message': 'Unknown response', 'data': None},
            {'status': True, 'message': 'SUCCESS', 'data': {}},
            {'status': True, 'message': 'SUCCESS', 'data': 'null'},
        )
        for body in cases:
            with self.subTest(body=body), self.assertRaises(RuntimeError):
                BrokerAdapter._extract_broker_rows(body, 'positions')

    def test_empty_orders_do_not_hide_broker_position(self):
        fixture = runtime_cases.BrokerAccountReadTests()
        fixture.setUp()
        fixture.connection.orderBook.return_value = {
            'status': True, 'message': 'SUCCESS', 'errorcode': '', 'data': None}
        fixture.refresh(fixture.at)
        view = fixture.trader.broker_account_status(fixture.at).observation
        self.assertEqual(view.positions[0].net_quantity, 65)
        self.assertEqual(view.orders, ())
        self.assertEqual(fixture.trader._completion_blockers(fixture.at), (
            'Broker reports open exposure', 'Broker trades and intraday positions need reconciliation',
        ))

    def test_success_null_positions_and_orders_are_valid_empty_account(self):
        fixture = runtime_cases.BrokerAccountReadTests()
        fixture.setUp()
        empty = {'status': True, 'message': 'SUCCESS', 'errorcode': '', 'data': None}
        fixture.connection.position.return_value = empty
        fixture.connection.orderBook.return_value = empty
        fixture.refresh(fixture.at)
        self.assertEqual(fixture.trader._completion_blockers(fixture.at), ())
        self.assertEqual(fixture.trader.broker_account_view(fixture.at).positions, ())


class BrokerTradeBookTests(unittest.TestCase):
    def setUp(self):
        self.fixture = runtime_cases.BrokerAccountReadTests()
        self.fixture.setUp()
        self.connection = self.fixture.connection
        self.trader = self.fixture.trader
        self.at = self.fixture.at
        self.trade = {
            'orderid': 'entry-1', 'fillid': 'fill-1', 'tradingsymbol': self.fixture.position['tradingsymbol'],
            'exchange': 'NFO', 'producttype': 'INTRADAY', 'transactiontype': 'BUY',
            'fillsize': '65', 'fillprice': '204.05', 'filltime': '10:29:59',
        }
        self.order = {
            'orderid': 'entry-1', 'status': 'cancelled', 'quantity': '130', 'filledshares': '65',
            'tradingsymbol': self.trade['tradingsymbol'], 'symboltoken': self.fixture.position['symboltoken'],
            'exchange': 'NFO', 'producttype': 'INTRADAY', 'transactiontype': 'BUY',
        }
        self.connection.orderBook.return_value = {'status': True, 'data': [self.order]}

    def refresh(self, at=None):
        at = at or self.at
        self.fixture.refresh(at)
        return self.trader.broker_account_status(at).observation

    def test_success_null_trades_are_empty_evidence_when_flat(self):
        empty = {'status': True, 'message': 'SUCCESS', 'errorcode': '', 'data': None}
        self.connection.orderBook.return_value = empty
        self.connection.position.return_value = empty
        self.connection.tradeBook.return_value = empty
        view = self.refresh()
        self.assertEqual(view.trades, ())
        self.assertEqual(self.trader._completion_blockers(self.at), ())

    def test_partial_fill_and_terminal_order_preserve_broker_facts(self):
        self.connection.tradeBook.return_value = {'status': True, 'data': [self.trade]}
        view = self.refresh()
        self.assertTrue(view.orders[0].terminal)
        self.assertEqual(view.orders[0].filled_quantity, 65)
        self.assertEqual(view.positions[0].net_quantity, 65)
        self.assertEqual(len(view.trades), 1)
        trade = view.trades[0]
        self.assertEqual((trade.order_id, trade.fill_id), ('entry-1', 'fill-1'))
        self.assertEqual((trade.quantity, trade.price, trade.side), (65, Decimal('204.05'), Side.BUY))
        self.assertIsNone(trade.token)
        self.assertEqual(trade.executed_at, self.at - timedelta(seconds=1))
        self.assertEqual(self.trader._completion_blockers(self.at), ('Broker reports open exposure',))

    def test_trade_book_lag_preserves_position_and_blocks_readiness(self):
        view = self.refresh()
        self.assertEqual(view.trades, ())
        self.assertEqual(view.positions[0].net_quantity, 65)
        self.assertIn('Broker order and trade books need reconciliation', self.trader._completion_blockers(self.at))
        self.assertEqual(self.trader.position_manager.positions['stale'].current_quantity, 130)

        self.connection.tradeBook.return_value = {'status': True, 'data': [self.trade]}
        refreshed = self.refresh(self.at + timedelta(seconds=2))
        self.assertIsNone(refreshed.trade_reconciliation_blocker())

    def test_trade_book_failure_cannot_hide_exposure_or_certify_flatness(self):
        for body, error in (
            (None, TimeoutError('transport')),
            ({'status': True, 'message': 'SUCCESS'}, None),
            ({'status': False, 'message': 'SUCCESS', 'data': None}, None),
            ({'status': True, 'data': [{'fillid': 'malformed'}]}, None),
        ):
            with self.subTest(body=body, error=error):
                self.connection.tradeBook.return_value = body
                self.connection.tradeBook.side_effect = error
                view = self.refresh()
                self.assertEqual(view.positions[0].net_quantity, 65)
                self.assertTrue(view.orders[0].terminal)
                self.assertIsNone(view.trades)
                self.assertIn('Broker trade book is unavailable or invalid', self.trader._completion_blockers(self.at))
        self.connection.orderBook.return_value = {'status': True, 'data': []}
        self.connection.position.return_value = {'status': True, 'data': []}
        self.assertEqual(self.refresh().completion_blockers(), ('Broker trade book is unavailable or invalid',))

    def test_identical_fill_repeats_count_once_and_conflicts_block(self):
        self.connection.tradeBook.return_value = {'status': True, 'data': [self.trade, dict(self.trade)]}
        view = self.refresh()
        self.assertEqual(len(view.trades), 1)
        self.assertIsNone(view.trade_reconciliation_blocker())

        self.connection.tradeBook.return_value['data'][1]['fillprice'] = '204.10'
        view = self.refresh(self.at + timedelta(seconds=2))
        self.assertIsNone(view.trades)
        self.assertIsNotNone(view.trade_reconciliation_blocker())
        self.assertEqual(view.positions[0].net_quantity, 65)

    def test_a_fill_must_agree_with_the_exact_broker_order_and_position(self):
        for changes, reason in (
            ({'orderid': 'different-id'}, 'Broker order and trade books need reconciliation'),
            ({'tradingsymbol': 'DIFFERENT'}, 'Broker order and trade books need reconciliation'),
            ({'transactiontype': 'SELL'}, 'Broker order and trade books need reconciliation'),
            ({}, 'Broker trades and intraday positions need reconciliation'),
        ):
            with self.subTest(changes=changes):
                self.connection.position.return_value = {'status': True, 'data': []}
                self.connection.tradeBook.return_value = {'status': True, 'data': [dict(self.trade, **changes)]}
                view = self.refresh()
                self.assertEqual(len(view.trades), 1)
                self.assertEqual(view.completion_blockers(), (reason,))


class CachedBrokerAuthTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.client.requestHeaders.return_value = {'X-PrivateKey': 'api-key', 'Content-type': 'application/json'}
        self.factory = patch('myQuant.live.login.SmartConnect', return_value=self.client)
        self.factory.start()
        self.addCleanup(self.factory.stop)
        self.manager = SmartAPISessionManager('api-key', 'CLIENT', '', '')
        self.manager.session_info = {'jwt_token': 'Bearer token', 'client_code': 'CLIENT',
                                     'refresh_token': 'refresh', 'feed_token': 'feed'}

    def valid(self, payload, *, http_status=200):
        response = Mock(status_code=http_status)
        response.json.return_value = payload
        with patch('requests.get', return_value=response) as get:
            accepted = self.manager.is_session_valid()
        return accepted, get

    def test_http_200_api_failure_is_not_a_valid_session(self):
        accepted, get = self.valid({'status': False, 'errorcode': 'AG8001', 'data': None})
        self.assertFalse(accepted)

    def test_profile_identity_must_match_configured_account(self):
        accepted, get = self.valid({'status': True, 'errorcode': '', 'data': {'clientcode': 'OTHER'}})
        self.assertFalse(accepted)

    def test_valid_profile_uses_required_headers_and_exactly_one_bearer(self):
        self.manager.session_info['jwt_token'] = 'Bearer Bearer token'
        accepted, get = self.valid({'status': True, 'errorcode': '', 'data': {'clientcode': 'CLIENT'}})
        self.assertTrue(accepted)
        options = get.call_args.kwargs
        self.assertEqual(options['headers']['Authorization'], 'Bearer token')
        self.assertEqual(options['headers']['X-PrivateKey'], 'api-key')
        self.assertEqual(options['timeout'], 10)
        self.assertFalse(options['allow_redirects'])

    def test_error_code_or_bad_transport_cannot_validate_session(self):
        for status, body in (
            (401, {'status': True, 'data': {'clientcode': 'CLIENT'}}),
            (200, {'status': True, 'errorcode': 'AG8001', 'data': {'clientcode': 'CLIENT'}}),
            (200, {'status': True, 'data': None}),
        ):
            with self.subTest(status=status, body=body):
                accepted, get = self.valid(body, http_status=status)
                self.assertFalse(accepted)
        with patch('requests.get', side_effect=TimeoutError):
            self.assertFalse(self.manager.is_session_valid())

    def test_cached_sdk_client_receives_bare_token(self):
        cached = dict(self.manager.session_info)
        with patch.object(self.manager, 'load_session', return_value=cached):
            result = self.manager.get_smartconnect(allow_login=False)
        self.assertIs(result, self.client)
        self.client.setAccessToken.assert_called_once_with('token')
        self.client.setRefreshToken.assert_called_once_with('refresh')
        self.client.setFeedToken.assert_called_once_with('feed')
        self.assertFalse(self.client.generateSession.called)

    def test_login_profile_read_uses_refresh_token_and_preserves_cache_format(self):
        from myQuant.utils.clock import configure_market_timezone
        configure_market_timezone('Asia/Kolkata')
        self.client.generateSession.return_value = {'status': True, 'data': {
            'jwtToken': 'Bearer token', 'feedToken': 'feed', 'refreshToken': 'refresh'}}
        self.client.getProfile.return_value = {'status': True, 'data': {'clientcode': 'CLIENT'}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            with patch('myQuant.live.login.SESSION_FILE', str(path)), patch('pyotp.TOTP.now', return_value='123456'):
                manager = SmartAPISessionManager('api-key', 'CLIENT', '1234', 'JBSWY3DPEHPK3PXP')
                manager.login()
            self.client.getProfile.assert_called_once_with('refresh')
            self.assertEqual(json.loads(path.read_text())['jwt_token'], 'Bearer token')


if __name__ == '__main__':
    unittest.main()
