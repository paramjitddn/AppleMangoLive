"""STREAM_PAPER recording must never decide, block or silently truncate trades."""
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from time import perf_counter_ns
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from myQuant.live import broker_adapter
from myQuant.live.paper_exit_capture import PaperExitCapture
from myQuant.tests.test_daily_risk_workflow import AT, stream_paper_manager
from myQuant.tests.test_execution_contract import contract
from myQuant.utils.clock import configure_market_timezone


class MarketRecorderTests(unittest.TestCase):
    def setUp(self):
        configure_market_timezone("Asia/Kolkata")
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manager = stream_paper_manager(self.root / "risk.json")
        self.manager.refresh_daily_risk(AT)
        self.config = self.manager.config

    def adapter(self, capacity=32):
        a = broker_adapter.BrokerAdapter.__new__(broker_adapter.BrokerAdapter)
        a.symbol = contract().symbol
        a._connection_subscribed = True
        a.connection_generation = 1
        a._broker_tick_count = 0
        a.ws_streamer = a.connection = None
        a.on_tick_callback = Mock()
        cfg = {**self.config, "logging": {"async_queue_maxsize": capacity}}
        with patch.object(broker_adapter, "TICK_LOG_DIR", self.root):
            a._init_tick_logging(cfg, AT)
        self.addCleanup(a.disconnect)
        return a

    def send(self, a, price=20000):
        tick = dict(exchange_timestamp=1234567890000, raw_price=price, raw_volume=20)
        with patch.object(broker_adapter, "_pre_convergence_instrumentor", None):
            a._handle_websocket_tick(tick, a.symbol)
        tick["raw_price"] = 1  # Callback-owned data must never be read later.

    def delay(self, writer):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def stall():
            started.set()
            release.wait(5)

        writer.submit(stall)
        self.assertTrue(started.wait(2))
        return release

    def test_stalled_writer_does_not_block_callback_or_partial_and_final_exits(self):
        a = self.adapter()
        writer = a.market_recorder
        release = self.delay(writer)
        capture = PaperExitCapture(a.tick_capture_path, self.config, contract(), self.manager, recorder=writer)
        self.manager.paper_capture = capture
        self.send(a)
        self.send(a, 20500)
        self.assertEqual(a.on_tick_callback.call_count, 2)
        self.assertEqual(a.tick_capture_written, 0)
        pid = self.manager.open_position(a.symbol, 200., AT, AT, entry_decision_id="buy-1")
        capture.record_position(pid, AT, tick=1)
        capture.begin_tick()
        at = AT + timedelta(seconds=1)
        self.manager.process_price_exits({"close": 205.0}, at, at)
        capture.record_position(None, at, tick=2)
        capture.finish_tick()
        self.assertFalse(self.manager.positions)
        capture.close(at=at, reason="Manual", requested_at=at, blockers=())
        release.set()
        a.disconnect()
        self.assertFalse(writer.thread.is_alive())
        self.assertTrue(a.get_tick_capture_status()["complete"])
        self.assertEqual(a.tick_capture_path.read_text().splitlines()[-2:],
                         ["1234567890000,200.0,20", "1234567890000,205.0,20"])
        events = [json.loads(line) for line in capture.path.read_text().splitlines()]
        self.assertEqual(events[1]["entry_decision_id"], "buy-1")
        self.assertEqual(events[2]["state"]["targets_executed"], [False, False])
        exits = [e for e in events if e["event"] == "paper_exit"]
        self.assertEqual([e["remaining_quantity"] for e in exits], [65, 0])
        self.assertLess(exits[0]["committed_ns"], exits[1]["action_ns"])
        self.assertEqual([(e["reason"], e["quantity"], e["tick"]) for e in events if e["event"] == "paper_exit"],
                         [("Take Profit 1", 65, 2), ("Take Profit 2", 65, 2)])
        self.assertEqual(events[-1]["open_positions"], 0)

    def test_full_queue_counts_both_omissions_and_preserves_trading(self):
        a = self.adapter(1)
        release = self.delay(a.market_recorder)
        self.send(a)
        self.send(a)
        a.market_recorder.submit(self.fail, "Dropped event must not run")
        self.assertEqual(a.on_tick_callback.call_count, 2)
        release.set()
        a.disconnect()
        status = a.get_tick_capture_status()
        self.assertFalse(status["complete"])
        self.assertEqual((status["attempted"], status["written"]), (2, 1))
        self.assertEqual((status["dropped_csv"], status["dropped_evidence_batches"]), (1, 1))
        self.assertFalse(a.tick_capture_path.exists())
        self.assertTrue(a.tick_capture_pending_path.is_file())

    def test_failed_csv_does_not_stop_next_callback(self):
        a = self.adapter()
        a.tick_writer = Mock()
        a.tick_writer.writerow.side_effect = [OSError("disk full"), None]
        self.send(a)
        self.send(a)
        a.disconnect()
        self.assertEqual(a.on_tick_callback.call_count, 2)
        self.assertEqual(a.tick_capture_written, 1)
        self.assertIn("disk full", a.get_tick_capture_status()["last_error"])
        self.assertFalse(a.tick_capture_path.exists())

    def test_evidence_failure_does_not_poison_csv(self):
        a = self.adapter()
        capture = PaperExitCapture(a.tick_capture_path, self.config, contract(), self.manager,
                                   recorder=a.market_recorder)
        capture._write("bad", value=float("nan"))
        self.send(a)
        capture.close(at=AT, reason="Manual", requested_at=AT, blockers=())
        a.disconnect()
        self.assertTrue(a.tick_capture_path.is_file())
        self.assertFalse(capture.path.exists())
        self.assertEqual(a.market_recorder.failed, 1)
        self.assertFalse(a.get_tick_capture_status()["complete"])

    def test_shutdown_timeout_is_bounded_and_never_certifies_a_late_file(self):
        a = self.adapter()
        writer = a.market_recorder
        release = self.delay(writer)
        self.send(a)
        writer.close(timeout=0.01)
        self.assertTrue(writer.timed_out)
        self.assertFalse(a.get_tick_capture_status()["complete"])
        release.set()
        writer.thread.join(2)
        self.assertFalse(writer.thread.is_alive())
        self.assertFalse(a.tick_capture_path.exists())

    def capture(self, **risk):
        self.manager = stream_paper_manager(self.root / "risk.json", **risk)
        self.manager.initialize_recovery(AT)
        self.manager.refresh_daily_risk(AT)
        result = PaperExitCapture(self.root / "test.csv", self.manager.config, contract(),
                                  self.manager, rules={"config_hash": "frozen",
                                  "entry": {"sha256": "entry"}, "avoid": {"sha256": "avoid"}})
        self.manager.paper_capture = result
        return result

    def finish(self, capture):
        capture.close(at=AT, reason="Manual", requested_at=AT, blockers=())
        self.assertFalse(capture.recorder.thread.is_alive())
        return [json.loads(x) for x in capture.path.read_text().splitlines()]

    def quote(self, c, generation=1, *, malformed=False, empty=False):
        raw = {"subscription_mode": 3, "exchange_type": 2, "token": contract().token, "sequence_number": 57,
               "best_5_buy_data": [dict(flag=1, quantity=65, price=19980 + i * 5) for i in range(5)],
               "best_5_sell_data": [dict(flag=0, quantity=130, price=20025 - i * 5) for i in range(5)]}
        if malformed:
            raw["best_5_sell_data"][0]["price"] = 19995
        if empty:
            raw["best_5_sell_data"] = []
        tick = SimpleNamespace(symbol=contract().symbol, identity_valid=True, exchange_ts=AT,
                               ingest_ts=AT, clock_valid=True, raw=raw, price_valid=True,
                               price=200., reasons=(), connection_generation=generation)
        c.record_tick(tick, SimpleNamespace(price_exit_allowed=True), None, (100, 125, 175))

    def test_depth_order_reconnect_repeated_time_and_isolated_invalid_book(self):
        c = self.capture()
        for generation, options in ((1, {}), (1, {"malformed": True}), (2, {"empty": True}), (2, {})):
            c.begin_tick()
            self.quote(c, generation, **options)
            c.finish_tick()
        records = self.finish(c)
        self.assertEqual(records[0]["config_hash"], "frozen")
        self.assertEqual(records[0]["avoid_rules_sha256"], "avoid")
        self.assertEqual(records[0]["strike"], 24000)
        self.assertEqual(len(records[0]["strategy_sha256"]), 64)
        ticks = [x for x in records if x["event"] == "tick"]
        self.assertEqual([t["tick"] for t in ticks], [1, 2, 3, 4])
        self.assertEqual([t["connection_generation"] for t in ticks], [1, 1, 2, 2])
        self.assertEqual([t["ask_status"] for t in ticks], ["OBSERVED", "INVALID_DEPTH", "EMPTY_ASK", "OBSERVED"])
        self.assertIsNone(ticks[1]["best_bid"])
        self.assertIsNone(ticks[2]["best_ask"])
        self.assertEqual(ticks[3]["bids"][0], [200, 65])
        self.assertEqual(ticks[3]["asks"][0], [200.05, 130])
        self.assertEqual(ticks[3]["asks"][-1], [200.25, 130])
        self.assertEqual(ticks[3]["queued_ns"], 125)
        self.assertLessEqual(ticks[3]["evidence_enqueued_ns"], ticks[3]["writer_started_ns"])
        self.assertEqual(records[-1]["ticks_without_two_sided_depth"], 2)
        self.assertTrue(records[-1]["recording_complete"])

    def test_entry_and_clock_exit_join_to_trusted_tick_and_recovered_trade_count(self):
        c = self.capture(bsl_arming_mode="DELAYED")
        c.begin_tick()
        self.quote(c)
        c.strategy_ready_ns = perf_counter_ns()
        pid = self.manager.open_position(contract().symbol, 200., AT, AT,
                                         lots_override=6, entry_decision_id="D1")
        c.record_position(pid, AT, tick=1)
        c.finish_tick()
        c.flatten_ready_ns = perf_counter_ns()
        self.manager.close_position_full(pid, 200., AT, "Manual", AT)
        c.record_position(None, AT + timedelta(seconds=2))
        first = self.finish(c)
        entry, = [e for e in first if e["event"] == "paper_entry"]
        self.assertEqual((entry["requested_quantity"], entry["quantity"]), (390, 130))
        self.assertTrue(entry["first_trade"])
        self.assertEqual((entry["reference_arming_level"], entry["stop_trigger"],
                          entry["reference_stop_limit"]), (194, 188, 187))
        self.assertEqual(entry["reference_buy_limit"], 200)
        sale, = [e for e in first if e["event"] == "paper_exit"]
        self.assertIsNone(sale["tick"])
        self.assertEqual(sale["price_tick"], 1)
        self.assertEqual(sale["entry_decision_id"], entry["entry_decision_id"])
        for row in (entry, sale):
            self.assertLessEqual(row["decision_ready_ns"], row["action_ns"])
            self.assertLessEqual(row["action_ns"], row["committed_ns"])

        c = self.capture(bsl_arming_mode="DELAYED")
        self.manager.open_position(contract().symbol, 200., AT, AT,
                                   base_sl_points_override=9, entry_decision_id="D2")
        second = self.finish(c)
        entry, = [e for e in second if e["event"] == "paper_entry"]
        self.assertFalse(entry["first_trade"])
        self.assertIsNone(entry["reference_arming_level"])
        self.assertNotEqual(first[0]["paper_session_id"], second[0]["paper_session_id"])

    def test_cts_waits_for_trusted_price_with_original_deadline(self):
        c = self.capture()
        pid = self.manager.open_position(contract().symbol, 200., AT, AT)
        due = AT + timedelta(seconds=75)
        self.manager.process_calendar_exits(due)
        ready = c.calendar_ready_ns
        self.assertIsNotNone(ready)
        c.begin_tick()
        self.quote(c)
        at = due + timedelta(seconds=11)
        self.manager.process_price_exits({"close": 200.}, at, at)
        c.record_position(None, at, tick=1)
        c.finish_tick()
        sale, = [e for e in self.finish(c) if e["event"] == "paper_exit"]
        self.assertEqual(sale["reason"], "CTS1")
        self.assertEqual(sale["decision_ready_ns"], ready)
        self.assertEqual(sale["cts_deadline"], self.manager._ensure_timezone(due).isoformat())
        self.assertEqual(sale["remaining_quantity"], 0)

    def test_engine_receives_tick_before_csv_handoff(self):
        a = self.adapter()
        order = []
        submit = a.market_recorder.submit
        def track(*args, **kwargs):
            order.append("record")
            submit(*args, **kwargs)

        a.on_tick_callback.side_effect = lambda *_: order.append("engine")
        a.market_recorder.submit = track
        self.send(a)
        self.assertEqual(order, ["engine", "record"])
