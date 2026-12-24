"""Offline G6.1 regression checks. No market data files or replay required."""
from copy import deepcopy
import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from myQuant.core.transaction_costs import CHARGE_KEYS
from myQuant.tools import gate_g61 as audit


class ReconciliationTests(TestCase):
    def setUp(self):
        self.cfg = audit.g6.build_case("sample.csv")
        self.src = dict(record="E108", origin="F34C")
        self.ref = {name: [dict.fromkeys(fields.split(), 0)]
                    for name, fields in audit.g6.FIELDS.items()}
        self.ref["session"][0].update(
            starting_capital=300000, special_reserve=0, risk_per_trade_percent=10,
            daily_loss_limit_percent=5, reserve_points=1, max_lots_enabled=False,
            max_lots_cap_on_loss_enabled=False, **{k: self.cfg["risk"][k] for k in CHARGE_KEYS})
        self.ref["positions"][0].update(
            entry_tick=215, entry_price=247.35, initial_stop=235.35, lot_size=65,
            zone="FIRST", requested_lots=18, approved_lots=2, final_lots=2, quantity=130)
        self.actual = deepcopy(self.ref)
        self.actual["positions"][0]["requested_lots"] = 24

    def check_session(self):
        return audit.reconcile_session(self.src, self.ref, self.actual, self.cfg)

    def test_first_trade_and_risk_limited_control(self):
        original = deepcopy(self.ref), deepcopy(self.actual)
        diff, rows = self.check_session()
        self.assertEqual((self.ref, self.actual), original)
        self.assertEqual([d["field"] for d in diff], ["requested_lots"])
        self.assertEqual((rows[0]["archived_calculated"], rows[0]["native_calculated"]), (18, 24))
        self.assertEqual(rows[0]["result"], "RECONCILED")
        self.src.update(record="D20", origin="F34B")
        for ledger in (self.ref, self.actual):
            ledger["positions"][0].update(entry_tick=32982, entry_price=126.6, initial_stop=114.6,
                                           requested_lots=34, zone="A", final_lots=4,
                                           approved_lots=4, quantity=260)
        diff, rows = self.check_session()
        self.assertEqual(diff, [])
        self.assertEqual(rows[0]["result"], "MATCH")

    def test_reject_other_differences_even_on_legacy_tick(self):
        for name, field in (("decisions", "allowed"), ("positions", "permission_lots"),
                            ("positions", "approved_lots"), ("positions", "quantity"),
                            ("positions", "zone_risk_budget"), ("session", "daily_remaining_end"),
                            ("tp1_ratchet", "adjusted_stop"), ("exit_legs", "exit_price")):
            with self.subTest(field=field), patch.dict(self.actual[name][0], {field: 999}):
                with self.assertRaisesRegex(ValueError, "Unexplained"):
                    self.check_session()

    def test_reject_wrong_requests_including_matching_wrong_values(self):
        for old, new in [(19, 24), (18, 25), (19, 19)]:
            self.ref["positions"][0]["requested_lots"] = old
            self.actual["positions"][0]["requested_lots"] = new
            with self.subTest(old=old, new=new), self.assertRaisesRegex(ValueError, "preliminary"):
                self.check_session()

    def test_reject_wrong_origin_reserve_or_out_of_scope_difference(self):
        with patch.dict(self.src, origin="F34B"), self.assertRaisesRegex(ValueError, "basis"):
            self.check_session()
        with patch.dict(self.ref["session"][0], special_reserve=100000):
            with self.assertRaisesRegex(ValueError, "basis"):
                self.check_session()
            self.src.update(record="E1", origin="F1_Z100")
            with self.assertRaisesRegex(ValueError, "Unexplained"):
                self.check_session()

    def test_reject_actual_reserve_use_even_if_identical(self):
        for ledger in (self.ref, self.actual):
            ledger["positions"][0]["zone_reserve_used"] = 1
        with self.assertRaisesRegex(ValueError, "actually used"):
            self.check_session()

    def test_changed_archive_stops_before_preflight(self):
        with patch.object(audit.g6, "file_hash", return_value="changed"), patch.object(
                audit.g6, "inputs") as preflight:
            with self.assertRaisesRegex(ValueError, "archive changed"):
                audit.verify()
            preflight.assert_not_called()

    def test_separate_report_never_overwrites_prior_evidence(self):
        _, rows = self.check_session()
        with TemporaryDirectory() as temp:
            folder = Path(temp) / "report"
            audit.write_report(folder, {"explained": 1}, rows)
            with self.assertRaises(FileExistsError):
                audit.write_report(folder, {}, [])
            self.assertEqual(json.loads((folder / "summary.json").read_text()), {"explained": 1})
            with (folder / "preliminary_sizing.csv").open(encoding="utf-8-sig") as f:
                row, = csv.DictReader(f)
            self.assertEqual((row["archived_request"], row["native_request"]), ("18", "24"))
