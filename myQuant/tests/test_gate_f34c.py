"""Offline tests for F3.4C. No recording, SDK or order transport required."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

from myQuant.tools import gate_f34c as study
from myQuant.tools.gate_f34a_rules import BLOCK, E, F, PARENT


class RepeatProtectionTests(unittest.TestCase):
    now = datetime(2025, 10, 7, 10, 10, 48, tzinfo=timezone(timedelta(hours=5, minutes=30)))

    def setUp(self):
        config = study.protected_config("example.csv")
        window = SimpleNamespace(last=None, quote_before_boundary=None,
            quotes=[(self.now-timedelta(seconds=s), price) for s,price in
                    [(181,202.),(30,206.),(10,208.),(2,209.95),(1,210.50)]])
        strategy = SimpleNamespace(_preentry_market_window=window, _zones=config["risk"]["zone_sizing"],
            _entry_tool_history={"momentum":[40,40,50,50]},
            entry_permission_engine=SimpleNamespace(_decision=SimpleNamespace),
            _size_new_entry=lambda decision, *_:decision)
        self.trader = SimpleNamespace(config=config, strategy=strategy,
            position_manager=SimpleNamespace(entries_opened_on=lambda _:1),
            source=SimpleNamespace(file_simulator=SimpleNamespace(index=len(window.quotes))))
        study.install(self.trader)

    def quote(self, price=211., offset=0, rule=PARENT, allowed=True, candidate=True):
        trader = self.trader
        window = trader.strategy._preentry_market_window
        timestamp = self.now + timedelta(microseconds=offset)
        trader._engine_tick_count = trader.source.file_simulator.index
        trader.source.file_simulator.index += 1
        window.last = timestamp
        window.quotes.append((timestamp, price))
        if candidate:
            decision = SimpleNamespace(allowed=allowed, lots=17, bsl_points=12,
                reason="allow" if allowed else "prior veto",
                telemetry=dict(matched_entry_rule_id=rule, entry_decision_id=str(len(window.quotes))))
            return trader.strategy._size_new_entry(decision, timestamp, price)

    def test_original_veto_and_multiple_repeats(self):
        self.assertEqual(self.quote().reason, BLOCK+F)
        for _ in range(3):
            blocked = self.quote()
            self.assertEqual((blocked.reason, blocked.allowed, blocked.lots), (study.REASON,False,0))
            self.assertEqual(blocked.telemetry["avoid_rule_ids"], [study.REPEAT])
        self.assertEqual([e["original_tick"] for e in self.trader.repeat_vetoes], [6,6,6])
        self.assertEqual(len(self.trader.strategy._preentry_market_window.quotes),9)

    def test_changed_price_releases_at_same_time(self):
        self.assertEqual(self.quote().reason, BLOCK+F)
        self.assertEqual(self.quote().reason, study.REASON)
        self.assertTrue(self.quote(price=210.95).allowed)

    def test_changed_timestamp_releases_at_same_price(self):
        self.assertEqual(self.quote().reason, BLOCK+F)
        self.assertTrue(self.quote(offset=1).allowed)

    def test_fresh_quote_still_passes_through_the_normal_rules(self):
        self.assertEqual(self.quote().reason, BLOCK+F)
        self.assertEqual(self.quote(price=211.2).reason, BLOCK+F)
        self.assertEqual(self.quote(price=211.2).reason, study.REASON)
        self.assertEqual(self.trader.repeat_vetoes[0]["original_tick"], 7)

    def test_intervening_change_without_candidate_invalidates_old_veto(self):
        self.assertEqual(self.quote().reason, BLOCK+F)
        self.quote(price=210.95,candidate=False)
        self.assertTrue(self.quote().allowed)

    def test_non_candidate_repeat_does_not_clear_the_veto(self):
        self.assertEqual(self.quote().reason, BLOCK+F)
        self.quote(candidate=False)
        self.assertEqual(self.quote().reason, study.REASON)

    def test_other_policy_and_first_trade_are_untouched(self):
        self.assertEqual(self.quote().reason, BLOCK+F)
        self.assertTrue(self.quote(rule="another rule").allowed)
        self.assertEqual(self.quote(allowed=False).reason,"prior veto")
        self.trader.position_manager.entries_opened_on = lambda _:0
        self.assertTrue(self.quote().allowed)
        self.assertFalse(self.trader.repeat_vetoes)

    def test_only_an_actual_f33f_veto_can_trigger_protection(self):
        for signal,action in ((E,"avoid"), (F,"reduce"), (None,"keep")):
            previous = dict(signal=signal, action=action, engine_tick=1,
                            timestamp=self.now.isoformat(), entry_price=211.)
            self.assertFalse(study.repeats_veto(previous,self.now,211.,2,[(self.now,211.)]*2))

    def test_config_change_is_isolated_and_non_paper_is_rejected(self):
        cfg = study.f1.config_to_json_dict(self.trader.config)
        self.assertTrue(cfg.pop("gate_f34c")["retain_f33f_on_repeat"])
        self.assertEqual(cfg,study.f1.config_to_json_dict(study.gate.build_case("example.csv",study.rules.C)))
        cfg["gate_f34c"] = {"retain_f33f_on_repeat": True}
        cfg["run_profile"] = "STREAM_LIVE"
        with self.assertRaisesRegex(ValueError, "FILE_PAPER"):
            study.install(SimpleNamespace(config=cfg))


if __name__ == "__main__":
    unittest.main()
