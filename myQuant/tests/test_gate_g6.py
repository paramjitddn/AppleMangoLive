"""Fast, offline G6 runner tests. No historical archives or broker required."""
from copy import deepcopy
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import signal
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

from myQuant.tools import gate_g6 as g


def empty():
    return dict(session=dict(ticks=3, available_ticks=3, last_tick="15:09:59",
                            daily_warning=False, daily_paused=False, daily_remaining_end=15000,
                            elapsed_seconds=.1),
                entry_sizing=[], exit_legs=[], decisions=[], tp1_ratchet=[])


class NativeTests(TestCase):
    def test_only_frozen_file_policy_and_offline_factories(self):
        cfg = g.build_case("sample.csv")
        self.assertEqual(cfg["file_policy"]["name"], "F38-B")
        self.assertFalse(any(k.startswith("gate_") for k in cfg))
        self.assertEqual(cfg["risk"]["zone_sizing"]["special_reserve"], 100000)
        with self.assertRaises(TypeError):
            cfg["file_policy"]["apple_absent"]["fraction"] = .5
        with patch.object(g, "PRODUCTION_FACTORIES") as factories:
            g.paper_components(cfg)
            for key in ("file_source", "paper_executor", "dummy_capital"):
                getattr(factories, key).assert_called_once_with(cfg)
            for change in (dict(run_profile="STREAM_LIVE"), dict(execution={"kind": "BROKER"}),
                           dict(capital={"kind": "BROKER"}), dict(data_source={"kind": "BROKER_STREAM"}),
                           dict(file_policy={})):
                with self.assertRaises(ValueError):
                    g.paper_components(dict(cfg, **change))
            factories.broker_stream_source.assert_not_called()
            factories.broker_executor.assert_not_called()
            factories.broker_capital.assert_not_called()

    def test_row_level_differences_include_same_time_and_same_total(self):
        a = g.ledger(1, empty())
        for name, fields in g.FIELDS.items():
            if name != "session":
                a[name] = [dict(dict.fromkeys(fields.split(), 1), entry_tick=t) for t in (5, 6)]
        b = deepcopy(a)
        b["decisions"][0]["reason"] = "changed"
        b["positions"][0].update(fraction=.25, zone_reserve_used=4, net_pnl=2)
        b["positions"][1]["net_pnl"] = 0
        b["tp1_ratchet"][1]["adjusted_stop"] = 100
        b["exit_legs"][0]["exit_price"] += 1e-9
        b["exit_legs"].pop()
        delta = list(g.differences("test", a, b))
        self.assertEqual({(d["tick"],d["field"]) for d in delta},
                         {(5,"reason"),(5,"fraction"),(5,"zone_reserve_used"),(5,"net_pnl"),
                          (6,"net_pnl"),(6,"adjusted_stop"),(6,"presence")})

    def test_missing_settlement_or_permission_fails(self):
        data = empty()
        data["decisions"] = [dict(entry_decision_id="d", engine_tick=7, entry_rule="test",
                                  executed=True, allowed=True)]
        with self.assertRaisesRegex(ValueError, "permission"):
            g.ledger(1, data)
        data["exit_legs"] = [dict(position_id="p", quantity=65, exit_reason="stop")]
        with self.assertRaisesRegex(ValueError, "quantities"):
            g.ledger(1, data)


class SequentialTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "GateG6"
        self.folder = self.out / "20260101_000000_000001"
        (self.folder / "Sessions").mkdir(parents=True)
        src = self.root / "ticks.csv"
        src.write_bytes(b"input")
        self.refs = [g.ledger(i, empty()) for i in (1,2)]
        self.plan = dict(sources=[dict(record=key, path=str(src), side="CE", sha256=g.file_hash(src))
                                  for key in ("E1","E2")], expected=g.totals(self.refs),
                         code_sha256="code", rules={}, exit_csv_sha256=g.file_hash(src))
        g.batch.save_json(self.folder / "plan.json", self.plan)
        for name, value in (("inputs",Mock(return_value=(self.plan, self.refs))),
                            ("fingerprint",Mock(return_value="code")), ("REFERENCE",src),
                            ("REFERENCE_SHA",g.file_hash(src)), ("rules_path",Mock(return_value=src)),
                            ("replay",Mock(side_effect=lambda *_: empty()))):
            p = patch.object(g,name,value)
            p.start()
            self.addCleanup(p.stop)

    def launch(self, *args):
        with redirect_stdout(StringIO()):
            return g.main(["--output", str(self.out), "--resume-latest", *args])

    def test_pause_resume_and_atomic_archive(self):
        self.assertEqual(self.launch("--check"), 0)
        g.replay.assert_not_called()
        self.assertEqual(self.launch("--max-sessions","1"), 0)
        first = g.checkpoint(self.folder,1)
        before = first.read_bytes()
        self.assertFalse((self.folder / g.ARCHIVE).exists())
        g.checkpoint(self.folder,2).with_suffix(".tmp").write_bytes(b"interrupted")
        self.assertEqual(self.launch(), 0)
        self.assertEqual(first.read_bytes(),before)
        with ZipFile(self.folder / g.ARCHIVE) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(json.loads(z.read("summary.json"))["status"],"MATCH")
        self.assertEqual(self.launch(), 0)
        self.assertEqual([c.args[0]["record"] for c in g.replay.call_args_list],["E1","E2"])

    def test_ctrl_c_finishes_one_session_and_restores_handler(self):
        original = signal.getsignal(signal.SIGINT)
        def request_pause(*_):
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
            return empty()
        g.replay.side_effect = request_pause
        self.assertEqual(self.launch(),0)
        self.assertTrue(g.checkpoint(self.folder,1).is_file())
        self.assertFalse(g.checkpoint(self.folder,2).exists())
        self.assertIs(signal.getsignal(signal.SIGINT),original)

    def test_reject_changed_plan_input_or_checkpoint(self):
        self.launch("--max-sessions","1")
        self.plan["code_sha256"] = "other"
        with self.assertRaisesRegex(ValueError, "Saved plan"):
            self.launch()
        self.plan["code_sha256"] = "code"
        (self.root / "ticks.csv").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "Changed recording"):
            self.launch()
        first = g.checkpoint(self.folder,1)
        doc = g.review.read(first)
        doc["data"]["session"]["ticks"] += 1
        g.batch.save_json(first,doc)
        with self.assertRaisesRegex(ValueError, "Damaged"):
            self.launch()
        self.assertEqual(g.replay.call_count,1)

    def test_incomplete_session_never_saved_and_real_mismatch_reported(self):
        g.replay.side_effect = RuntimeError("dropped diagnostics")
        with self.assertRaisesRegex(RuntimeError, "dropped diagnostics"):
            self.launch()
        self.assertFalse(g.checkpoint(self.folder,1).exists())
        changed = empty()
        changed["session"]["daily_remaining_end"] -= 100
        g.replay.side_effect = [changed,empty()]
        self.assertEqual(self.launch(),1)
        with ZipFile(self.folder / g.ARCHIVE) as z:
            self.assertEqual(json.loads(z.read("summary.json"))["status"], "DIFFERENCES")
            self.assertIn("daily_remaining_end",z.read("Analysis/differences.csv").decode())
