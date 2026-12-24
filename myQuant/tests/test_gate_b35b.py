"""Offline pre-TP1 evidence cannot observe later ticks, sales, or labels."""
from datetime import datetime, timedelta, timezone
import csv
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from zipfile import ZipFile

from openpyxl import Workbook

from myQuant.tools import gate_b35b as study


T0 = datetime(2026, 2, 2, 10, tzinfo=timezone.utc)


def tape(seconds, prices):
    return ([T0+timedelta(seconds=t) for t in seconds], prices, [0.]*len(prices))


def example():
    ticks = tape([0, 2, 5, 10, 20], [200., 199., 200., 202., 205.])
    times, prices, _ = ticks
    entry = dict(recording='1', side='PE', policy='first_r0', first_trade='True',
                 position_id='p', entry_decision_id='d', entry_rule='x', quantity='130',
                 entry_time=T0.isoformat(), entry_price='200', entry_tick='1', exit_tick='5')
    event = dict(timestamp=T0.isoformat(), decision_telemetry=dict(entry_decision_id='d', entry_atr=.5),
                 execution_telemetry=dict(executed_qty=130, position_id='p'),
                 analysis_telemetry=dict(price=200))
    legs = [dict(exit_reason=f'Take Profit {i-2}', exit_time=times[i].isoformat(),
                 exit_price=prices[i], entry_decision_id='d', position_id='p',
                 quantity=65, gross_pnl=65*(prices[i]-200), net_pnl=65*(prices[i]-200)-50)
            for i in [3, 4]]
    sale = dict(tp1_tick=4, tp1_time=times[3].isoformat(), tp1_price=202, tp1_quantity=65)
    return ticks, entry, event, legs, sale


class PreTP1Tests(TestCase):
    def test_pre_entry_excludes_buy_and_later_same_timestamp(self):
        t = tape([-6, -1, 0, 0], [193, 195, 200, 250])
        e = example()[2]
        f = study.entry_features(t, 2, e)
        self.assertEqual(f['prior_5s_move'], 2)
        self.assertEqual(f['move_1t'], 5)
        self.assertNotIn('prior_60s_move', f)
        t[1][3] = 1
        self.assertEqual(f, study.entry_features(t, 2, e))

    def test_asof_no_future_leakage_or_lookahead_for_checkpoint(self):
        t = tape([0, 1, 3, 4, 5.01], [200, 199, 200, 201, 220])
        state = study.snapshot(t, 0, T0+timedelta(seconds=5), .5)
        self.assertEqual(state['mae_pts'], 1)
        self.assertEqual(state['mfe_pts'], 1)
        self.assertEqual(state['below_entry_time_share'], .4)
        self.assertEqual(state['bounce_pts'], 2)
        self.assertEqual(state['crosses_entry'], 2)
        self.assertEqual(state['move_atr'], 2)
        self.assertEqual(state['asof_tick'], 4)
        t[1][4] = 100
        t[2][4] = 3000
        self.assertEqual(state, study.snapshot(t, 0, T0+timedelta(seconds=5), .5))

    def test_stalls_and_insufficient_history(self):
        t = tape([0, 1, 15], [200, 201, 203])
        self.assertIsNone(study.snapshot(t, 0, T0+timedelta(seconds=5), .3))
        self.assertEqual(study.lookback(t, 2, 5), {})
        self.assertIsNone(study.snapshot(t, 0, T0+timedelta(seconds=.5), .3))

    def test_volume_reset_zero_and_flat_price(self):
        w = study.window(*tape([0, 1], [199, 199]), 0, 1)
        for field in ('volume_per_s', 'signed_efficiency', 'range_position', 'uptick_share'):
            self.assertIsNone(w[field])
        t, p, _ = tape([0, 1, 2], [199, 200, 201])
        self.assertIsNone(study.window(t, p, [10, 9, 11], 0, 2)['volume_per_s'])
        self.assertEqual(study.window(t, p, [10, 10, 30], 0, 2)['volume_per_s'], 10)

    def test_sale_at_checkpoint_and_exact_ten_second_tp2(self):
        fields, points, target = study.observe(*example(), 10)
        self.assertEqual([x['seconds'] for x in points], [5])
        self.assertEqual(target['label'], 'hit')
        self.assertEqual(target['fixed_pts'], 3.5)
        self.assertFalse(target['slow_tp2'])
        for field in ('terminal_tick','final_reason','label','slow_tp2','net_pts','tp1_seconds'):
            self.assertNotIn(field, fields)
            self.assertNotIn(field, points[0])

    def test_only_settlement_is_a_hit_and_finalizer_is_censored(self):
        t, e, ev, legs, _ = example()
        # An apparent target touch without an actual first sale is not a hit.
        final = dict(legs[-1], quantity=130, exit_reason='CTS1')
        _, points, outcome = study.observe(t, e, ev, [final], None, 10)
        self.assertEqual(outcome['label'], 'miss')
        self.assertFalse(points[-1]['usable'])
        final['exit_reason'] = 'Engine Loop Ended Finalizer'
        self.assertEqual(study.outcome([final], None, 10)[0], 'censored')
        with self.assertRaises(ValueError):
            study.outcome(legs, None, 10)

    def test_wrong_source_tick_or_identity_rejected(self):
        t, e, ev, legs, ratchet = example()
        with self.assertRaises(ValueError):
            study.observe(t, dict(e, entry_tick=2), ev, legs, ratchet, 10)
        with self.assertRaises(ValueError):
            study.observe(t, dict(e, position_id='unknown'), ev, legs, ratchet, 10)
        with self.assertRaises(ValueError):
            study.observe(t, e, ev, legs, dict(ratchet, tp1_price=201.5), 10)

    def test_workbook_continuation_and_checksum(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/'test.xlsx'
            wb = Workbook()
            meta = dict(case_id='test', source_sha256='s', config_hash='c',
                        entry_rules_sha256='e', avoid_rules_sha256='a')
            ws = wb.active
            ws.title = 'Run Metadata'
            ws.append(list(meta))
            ws.append(list(meta.values()))
            log = wb.create_sheet('SessionLog 2')
            log.append(['message','continuation'])
            payload = json.dumps(example()[2])
            log.append(['[ENTRY_ANALYSIS] '+payload[:50],payload[50:]])
            wb.save(path)
            row = dict(meta, workbook_sha256=study.file_hash(path))
            self.assertEqual(study.read_events(path, row)['d'], example()[2])
            with self.assertRaises(ValueError):
                study.read_events(path, dict(row, workbook_sha256='different'))

    def test_ties_reversal_and_thin_samples(self):
        self.assertEqual(study.auc([1, 2], [1, 2]), .5)
        self.assertIsNone(study.auc([], [1]))
        pairs = []
        for i, (label, val) in enumerate([('hit',3),('miss',1),('hit',0),('miss',4)]):
            pairs.append(({'x':val},dict(date=str(i), recording=i//2, entry_rule='r', premium_band=100,
                                         label=label, net_pts=1, slow_tp2=i==2)))
        row = study.compare(pairs, 'x', '2')
        self.assertFalse(row['supported'])
        self.assertEqual(row['early_auc'], 1)
        self.assertEqual(row['late_auc'], 0)
        self.assertEqual(row['cutoff'], 1)
        self.assertEqual(row['late_flagged_slow_tp2'], 1)

    def test_censoring_age_cohorts_and_zip(self):
        entry, checkpoints, result = study.observe(*example(), 10)
        dead = dict(result, position_id='end', label='censored')
        tables = study.reports([entry,dict(entry,position_id='end')], checkpoints,
                               [result, dead], [{'last_tick':T0.isoformat()}])
        self.assertEqual(tables['cohorts'][0]['n'], 1)
        self.assertEqual(len(tables['outcomes']), 2)
        self.assertEqual(tables['cohorts'][9]['n'], 1)
        self.assertEqual(tables['cohorts'][18]['n'], 0)
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/'evidence.zip'
            study.package(path, tables, {})
            with ZipFile(path) as z:
                self.assertIsNone(z.testzip())
                rows = list(csv.DictReader(io.StringIO(z.read('entry.csv').decode('utf-8-sig'))))
                self.assertEqual(len(rows), 2)
                self.assertNotIn('label', rows[0])
