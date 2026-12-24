"""F3.6C thresholds and integration with the existing offline F35-C adapter."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
import unittest

from myQuant.tools import gate_f36c as g


class RecoveryTests(unittest.TestCase):
    def test_boundaries_and_control(self):
        args = [-1, 2, .05, 50, .1, .3]
        self.assertTrue(g.classify(*args)["ordinary_only"])
        for i, v in enumerate((0, 0, 0, 51, 0)):
            case = args.copy()
            case[i] = v
            self.assertFalse(g.classify(*case)["ordinary_only"])
        control = g.classify(-8.25, 2.4, .65, 40, -.018, .336)
        self.assertTrue(control["incomplete"] and control["fresh"])
        self.assertFalse(control["ordinary_only"])
        with self.assertRaises(ValueError):
            g.classify(-1, 1, .5, 50, float("nan"), .2)

    def test_frozen_scope(self):
        cfg = g.build_case("tick.csv")
        with self.assertRaises(TypeError):
            cfg["gate_f36c"]["momentum_max"] = 90
        original = g.f1.config_to_json_dict(cfg)
        self.assertEqual(original.pop("gate_f36c"), g.PARAMS)
        self.assertEqual(original, g.f1.config_to_json_dict(g.old.build_case("tick.csv", g.old.C)))
        with self.assertRaises(ValueError):
            g.install(NS(config=dict(run_profile="STREAM_LIVE")))

    def test_preceding_price_excludes_entry_and_last_boundary_tick_wins(self):
        now = datetime(2026,1,1,12,tzinfo=timezone.utc)
        quotes = [(now-timedelta(seconds=s), p) for s,p in
                  [(60,201),(60,197),(1,199),(0,300)]]
        w = NS(last=now, quotes=quotes, quote_before_boundary=(now-timedelta(seconds=181),201))
        x = g.measure(w, [.1]*6, dict(earlier=2,scores=[40,50,50]), g.PARAMS)
        self.assertEqual((x["pre180"],x["pre60"]),(-2,2))
        self.assertTrue(x["ordinary_only"])
        w.quote_before_boundary = None
        with self.assertRaises(ValueError):
            g.measure(w, [.1]*6, dict(earlier=1,scores=[50]*3), g.PARAMS)

    def test_only_withdraw_never_promote_or_leak(self):
        cfg = g.build_case("tick.csv")
        normal = cfg["risk"]["zone_sizing"]
        now = datetime(2026,1,1,12,tzinfo=timezone.utc)
        quotes = [(now-timedelta(seconds=s),p) for s,p in
                  [(180,205),(60,196),(30,197),(10,199),(2,199.5),(1,200),(0,201)]]
        hist = dict(momentum=[50]*4, ema_gap=[.1]*6)
        strategy = NS(_zones=normal, _entry_tool_history=hist, base_sl_points=12,
                      _preentry_market_window=NS(last=now, quotes=quotes, quote_before_boundary=None))
        strategy._size_new_entry = lambda *a: g.old.PARENT in strategy._zones["priority_rules"]
        manager = NS(entries_opened_on=lambda t: 1,
                     config_accessor=NS(get_current_instrument_param=lambda k:65),
                     zone_entry_size=lambda *a,**k:dict(ordinary_lots=18,zone_lots=25))
        trader = NS(strategy=strategy,config=cfg,position_manager=manager,_engine_tick_count=6,
                    source=NS(file_simulator=NS(index=7)))
        g.install(trader)
        dec = NS(allowed=True, bsl_points=12, telemetry=dict(
            matched_entry_rule_id=g.old.PARENT, entry_decision_id="d"))
        def priority():
            result = strategy._size_new_entry(dec, now, 201)
            self.assertIs(strategy._zones, normal)
            return result
        self.assertFalse(priority())
        self.assertTrue(trader.recoveries[-1]["withdrawn"])
        hist["ema_gap"][0] = -.1
        self.assertTrue(priority())
        # Existing F35-C withholding still wins during a fresh crossover.
        hist["momentum"] = [40]*4
        quotes[2] = (quotes[2][0],201)
        self.assertFalse(priority())
        self.assertFalse(trader.recoveries[-1]["promoted"])
        manager.entries_opened_on = lambda t: 0
        self.assertFalse(priority())
        self.assertEqual(len(trader.recoveries),3)


if __name__ == "__main__":
    unittest.main()
