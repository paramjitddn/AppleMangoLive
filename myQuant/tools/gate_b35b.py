"""Gate B3.5B. Offline pre-TP1 study using settled FILE_PAPER archives.

Default PE source is B3.5A first_r0. CE uses B3.3 conditional independently.
No replay, strategy changes, or broker connection. See GATE_B35B.md.
"""
import argparse
from bisect import bisect_left, bisect_right
from collections import defaultdict
import csv
from datetime import datetime, timedelta
from hashlib import sha256
from io import BytesIO, StringIO
import json
from math import isclose, isfinite
from pathlib import Path
from statistics import median
from zipfile import ZipFile, ZIP_DEFLATED

import pandas as pd
from openpyxl import load_workbook

from myQuant.config.defaults import GATE_B33, GATE_B35A
from myQuant.live.paper_calibration import file_hash

CHECKPOINTS = (5, 10, 15, 20, 30, 45, 60)
LOOKBACKS = (5, 15, 30, 60)
MAX_AGE = 2.0  # Analysis quality flag only. Does not configure the feed monitor.
# Explicit whitelist. Never score exit statistics, identifiers or order sizes.
DECISION = """entry_atr entry_atr_slope entry_ema_gap_signed momentum_quality
momentum_delta_last3 green_ticks ema_gap_slope_points ema_gap_delta_last3
ema_gap_delta_last5 atr_relative_delta5 fast_slope_atr slow_slope_atr
price_above_fast_atr adverse_points_recent_high adverse_points_session_high
adverse_recent_velocity seconds_since_last_entry entry_time_seconds
signed_drift_fraction_30s signed_drift_fraction_180s price_range_position_180s
entry_atr_to_median_180s bearish_ema_share_180s recent_high_distance_atr""".split()
ANALYSIS = """atr_delta_last3 atr_delta_last5 ema_fast_slope_points ema_slow_slope_points
rebound_age_seconds_180s rebound_decline_points_180s rebound_points_per_second_180s
rebound_size_atr_180s rebound_giveback_points_180s rebound_unrecovered_fraction_180s
rebound_last_5s_gain_fraction_180s""".split()
KEY = ('side', 'policy', 'recording', 'position_id', 'entry_decision_id',
       'date', 'first_trade', 'entry_rule', 'entry_time', 'entry_tick')
SOURCES = {
    'PE': (GATE_B35A['output'], 'GateB35A_analysis.zip', 'first_r0'),
    'CE': (GATE_B33['output'], 'GateB33_analysis.zip', 'conditional'),
}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def numeric(value):
    if value is None or value == '':
        return None
    value = float(value)
    return value if isfinite(value) else None


def ratio(n, d):
    return n / d if d else None


def duration(a, b):
    return (b - a).total_seconds()


def window(times, prices, volumes, start, end):
    """Inclusive contiguous tick slice. No access to the remainder of the recording."""
    px = prices[start:end+1]
    moves = [b-a for a, b in zip(px, px[1:])]
    elapsed = duration(times[start], times[end])
    path = sum(map(abs, moves))
    move = px[-1] - px[0]
    lo, hi = min(px), max(px)
    gaps = [duration(times[j-1], times[j]) for j in range(start+1, end+1)]
    vol = volumes[start:end+1]
    # Cumulative quantity only. Never use future activity to decide availability.
    usable = (all(isfinite(v) and v >= 0 for v in vol) and vol[-1] > 0
              and all(b >= a for a, b in zip(vol, vol[1:])))
    return dict(move=move, range_pts=hi-lo, path_pts=path, signed_efficiency=ratio(move, path),
                range_position=ratio(px[-1]-lo, hi-lo), uptick_share=ratio(
                    sum(v > 0 for v in moves), sum(v != 0 for v in moves)),
                ticks=len(moves), max_gap_s=max(gaps, default=0),
                mean_abs_tick=ratio(path, len(moves)),
                volume_per_s=ratio(vol[-1]-vol[0], elapsed) if usable else None)


def lookback(tape, i, seconds):
    times, prices, volumes = tape
    boundary = times[i] - timedelta(seconds=seconds)
    j = bisect_right(times, boundary, 0, i) - 1
    if j < 0 or duration(times[j], boundary) > MAX_AGE:
        return {}
    return window(times, prices, volumes, j, i)


def entry_features(tape, i, event):
    times, prices, _ = tape
    decision, analysis = event['decision_telemetry'], event['analysis_telemetry']
    row = {k: numeric(decision.get(k)) for k in DECISION}
    row.update({k: numeric(analysis.get(k)) for k in ANALYSIS})
    row['premium'] = prices[i]
    for ticks in (1, 3, 10):
        row[f'move_{ticks}t'] = prices[i]-prices[i-ticks] if i >= ticks else None
    # Strict pre-entry windows end one source tick before the BUY, even on ties.
    row['prior_tick_age_s'] = duration(times[i-1], times[i]) if i else None
    if i and row['prior_tick_age_s'] <= MAX_AGE:
        for secs in LOOKBACKS:
            stats = lookback(tape, i-1, secs)
            row.update({f'prior_{secs}s_{k}': v for k, v in stats.items()})
    last, total = row.get('prior_5s_move'), row.get('prior_15s_move')
    row['prior_acceleration'] = (last/5 - (total-last)/10
                                 if last is not None and total is not None else None)
    activity = row.get('prior_60s_mean_abs_tick')
    if activity is not None:
        row['prior_tick_move_pct'] = 100*activity/prices[i]
        row['prior_tick_move_atr'] = ratio(activity, row['entry_atr'])
        short = row.get('prior_15s_mean_abs_tick')
        if short is not None:
            row['prior_activity_ratio_15_60'] = ratio(short, activity)
    return row


def snapshot(tape, start, at, atr):
    """State at a fixed elapsed time. Use only ticks timestamped at or before it."""
    times, prices, _ = tape
    end = bisect_right(times, at, start) - 1
    age = duration(times[end], at)
    if end == start or age > MAX_AGE:
        return None
    row = window(*tape, start, end)
    x = [round(p-prices[start], 8) for p in prices[start:end+1]]
    high, low, now = max(x), min(x), x[-1]
    peak, trough = start+x.index(high), start+x.index(low)
    span = duration(times[start], at)
    below = sum(duration(times[k], times[k+1] if k < end else at)
                for k in range(start, end+1) if x[k-start] < 0)
    row.update(price_age_s=age, asof_tick=end+1, mfe_pts=high, mae_pts=-low,
               giveback_pts=high-now, bounce_pts=now-low, move_atr=ratio(now, atr),
               mae_atr=ratio(-low, atr), mfe_atr=ratio(high, atr),
               seconds_since_high=duration(times[peak], at),
               seconds_since_low=duration(times[trough], at),
               below_entry_time_share=below/span,
               crosses_entry=sum((a < 0) != (b < 0) for a, b in zip(x, x[1:])),
               touched_plus_1=int(high >= 1), touched_minus_1=int(low <= -1),
               rebound_speed=ratio(now-low, duration(times[trough], times[end])))
    j = bisect_right(times, at-timedelta(seconds=5), start, end+1) - 1
    if j >= start and duration(times[j], at) <= 5+MAX_AGE:
        row['last_5s_move'] = prices[end]-prices[j]
    return row


def read_tape(path, session):
    # Vectorised reader for the two archived formats only. Require explicit zones,
    # never infer a timezone or sort, deduplicate, resample or forward-fill prices.
    raw = path.read_bytes()
    require(sha256(raw).hexdigest() == session['source_sha256'], f'Changed ticks: {path}')
    df = pd.read_csv(BytesIO(raw), comment='#', usecols=['timestamp', 'price', 'volume'])
    require(len(df) == int(session['available_ticks']), f'Tick count mismatch: {path}')
    ts = df.timestamp
    if pd.api.types.is_numeric_dtype(ts):
        require(ts.between(10**12, 10**13-1).all(), f'Expected epoch milliseconds: {path}')
        stamps = pd.to_datetime(ts, unit='ms', utc=True)
    else:
        require(ts.str.contains(r'(?:[+-]\d\d:\d\d|Z)$', na=False).all(), f'Missing offset: {path}')
        stamps = pd.to_datetime(ts, format='mixed', utc=True)
    size = int(session['ticks'])
    stamps = stamps.iloc[:size]
    prices = df.price.iloc[:size].astype(float).tolist()
    require(0 < size <= len(df) and stamps.is_monotonic_increasing and
            all(isfinite(p) and p > 0 for p in prices), f'Invalid tape: {path}')
    return (list(stamps.array.to_pydatetime()), prices,
            pd.to_numeric(df.volume.iloc[:size], errors='coerce').astype(float).tolist())


def read_events(book, session):
    require(file_hash(book) == session['workbook_sha256'], f'Changed workbook: {book}')
    wb = load_workbook(book, read_only=True, data_only=True)
    events = {}
    try:
        keys, values = list(wb['Run Metadata'].values)[:2]
        meta = dict(zip(keys, values))
        for key in ('case_id', 'source_sha256', 'config_hash', 'entry_rules_sha256', 'avoid_rules_sha256'):
            require(meta[key] == session[key], f'Metadata mismatch {key} in {book}')
        for sheet in wb:
            if sheet.title != 'SessionLog' and not sheet.title.startswith('SessionLog '):
                continue
            for cells in sheet.iter_rows(min_row=2, values_only=True):
                if '[ENTRY_ANALYSIS] ' not in str(cells[0]):
                    continue
                # Excel splits long JSON records across columns, never match by clock alone.
                text = ''.join(str(v) for v in cells if v is not None)
                event = json.loads(text.split('[ENTRY_ANALYSIS] ', 1)[1])
                did = event['decision_telemetry']['entry_decision_id']
                require(did and did not in events, f'Duplicate entry event in {book}')
                events[did] = event
    finally:
        wb.close()
    return events

def filled_index(tape, tick, time, price, label):
    i = int(tick)-1
    require(0 <= i < len(tape[0]) and tape[0][i] == datetime.fromisoformat(time)
            and isclose(tape[1][i], float(price), abs_tol=1e-7),
            f'{label} does not match source tick {tick} at {time}')
    return i


def outcome(sales, ratchet, fast_seconds):
    # A recorded TP1 sale is the only positive label. An incomplete observation
    # is neither a failed trade nor a negative example for calibration.
    hits = [leg for leg in sales if leg['exit_reason'] == 'Take Profit 1']
    require(len(hits) == int(bool(ratchet)), 'TP1 settlement mismatch')
    final = sales[-1]['exit_reason']
    if not hits:
        if final in ('Engine Loop Ended Finalizer', 'Session End'):
            return 'censored', False
        require(final != 'Take Profit 2', 'TP2 without TP1')
        return 'miss', False
    require(sales[0] == hits[0] and hits[0]['exit_time'] == ratchet['tp1_time']
            and float(hits[0]['exit_price']) == float(ratchet['tp1_price'])
            and int(hits[0]['quantity']) == int(ratchet['tp1_quantity']), 'Inconsistent TP1 leg')
    slow = final == 'Take Profit 2' and duration(
        datetime.fromisoformat(ratchet['tp1_time']), datetime.fromisoformat(sales[-1]['exit_time'])
    ) > fast_seconds
    return 'hit', slow


def observe(tape, entry, event, sales, ratchet, fast_seconds):
    did, pid = entry['entry_decision_id'], entry['position_id']
    t, px, _ = tape
    a = filled_index(tape, entry['entry_tick'], entry['entry_time'], entry['entry_price'], 'BUY')
    qty = int(entry['quantity'])
    require(sales and all(r['entry_decision_id'] == did and r['position_id'] == pid for r in sales)
            and sum(int(r['quantity']) for r in sales) == qty, f'Unsettled entry {did}')
    execution = event['execution_telemetry']
    require(event['decision_telemetry']['entry_decision_id'] == did and execution['position_id'] == pid
            and int(execution['executed_qty']) == qty and datetime.fromisoformat(event['timestamp']) == t[a]
            and isclose(float(event['analysis_telemetry']['price']), px[a]), f'Entry mismatch {did}')
    final = sales[-1]
    c = filled_index(tape, entry['exit_tick'], final['exit_time'], final['exit_price'], 'Final exit')
    label, slow = outcome(sales, ratchet, fast_seconds)
    b = (filled_index(tape, ratchet['tp1_tick'], ratchet['tp1_time'], ratchet['tp1_price'], 'TP1')
         if ratchet else c)
    require(a <= b <= c, f'Invalid event sequence {did}')
    entry['date'] = entry['entry_time'][:10]
    keys = {key: entry[key] for key in KEY}
    features = entry_features(tape, a, event)
    require(len(sales) in (1, 2) and (len(sales) == 1 or ratchet), 'Unexpected exit sequence')
    gross = sum(float(s['gross_pnl']) for s in sales)/qty
    net = sum(float(s['net_pnl']) for s in sales)
    fixed = sum(float(s['exit_price'])-px[a] for s in sales)/len(sales)
    target = dict(**keys, label=label, terminal_tick=b+1, terminal_s=duration(t[a], t[b]),
                  terminal_event=sales[0]['exit_reason'], tp1_seconds=duration(t[a], t[b]) if ratchet else None,
                  final_reason=final['exit_reason'], slow_tp2=slow, fixed_pts=fixed,
                  gross_pts=gross, net_pts=net/qty, net_inr=net)
    points = []
    for second in CHECKPOINTS:
        at = t[a]+timedelta(seconds=second)
        if at >= t[b]:
            break  # Includes a TP1 or exit exactly at the boundary.
        state = snapshot(tape, a, at, features['entry_atr'])
        if state is not None:
            state['activity_vs_prior_60s'] = ratio(state['mean_abs_tick'],
                                                    features.get('prior_60s_mean_abs_tick'))
        points.append(dict(**keys, seconds=second, usable=state is not None, **(state or {})))
    return dict(**keys, **features), points, target


def collect(archive, side, policy):
    entries, checkpoints, targets, sessions = [], [], [], []
    case = 'RA8_300K_10_' + policy
    with ZipFile(archive) as z:
        plan = json.loads(z.read('plan.json'))
        require(case in plan['cases'], f'No {case} in {archive}')

        def rows(name):
            with z.open(f'{case}/{name}.csv') as f:
                return [r for r in csv.DictReader(StringIO(f.read().decode('utf-8-sig')))
                        if r['side'] == side]

        ledger = defaultdict(list)
        legs = defaultdict(list)
        ratchets = {}
        for r in rows('entry_sizing'):
            ledger[r['recording']].append(r)
        for r in rows('exit_legs'):
            legs[r['recording'], r['position_id']].append(r)
        for r in rows('tp1_ratchet'):
            key = r['recording'], r['position_id']
            require(key not in ratchets, 'Duplicate TP1')
            ratchets[key] = r
        files = rows('sessions')
    require(files and len(files) == len(set(r['source_sha256'] for r in files))
            == sum(src['side'] == side for src in plan['sources']), 'Missing or repeated recordings')
    for i, session in enumerate(files, 1):
        rec = session['recording']
        src = plan['sources'][int(rec)-1]
        require(src['side'] == side and session['policy'] == policy
                and src['sha256'] == session['source_sha256']
                and session['run_profile'] == 'FILE_PAPER'
                and session['entry_diagnostics_complete'] == 'True'
                and all(session[f'{k}_rules_sha256'] == plan['rules'][k] for k in ('entry', 'avoid')),
                f'Incomplete or conflicting recording {rec}')
        book = archive.parent / case / 'Workbooks' / session['workbook']
        tape = read_tape(Path(src['path']), session)
        events = read_events(book, session)
        buys = ledger.pop(rec, [])
        require(len(buys) == int(session['accepted_entries']) == len(events), f'Entry count {rec}')
        group = []
        seen_dates = set()
        for buy in sorted(buys, key=lambda r: int(r['entry_tick'])):
            day = buy['entry_time'][:10]
            require(buy['first_trade'] == str(day not in seen_dates) and buy['policy'] == policy,
                    f'Trade sequence {rec}')
            seen_dates.add(day)
            key = rec, buy['position_id']
            entry, snapshots, target = observe(
                tape, buy, events.pop(buy['entry_decision_id']), legs.pop(key), ratchets.pop(key, None),
                plan['thresholds']['fast_tp2_seconds'])
            target['premium_band'] = int(entry['premium']//50)*50
            entries.append(entry)
            checkpoints.extend(snapshots)
            group.append(target)
        require(sum(r['label'] == 'hit' for r in group) == int(session['committed_tp1'])
                and isclose(sum(r['net_inr'] for r in group), float(session['net_pnl']), abs_tol=1e-5),
                f'Unreconciled session {rec}')
        targets.extend(group)
        sessions.append({k: session[k] for k in ('recording', 'side', 'policy', 'source_file',
                        'source_sha256', 'workbook_sha256', 'config_hash', 'entry_rules_sha256',
                        'avoid_rules_sha256', 'last_tick', 'accepted_entries', 'committed_tp1',
                        'tp_points', 'cts_seconds')})
        if i % 10 == 0 or i == len(files):
            print(f'{side} {i}/{len(files)} recordings, {len(entries)} closed positions', flush=True)
    require(len({(s['tp_points'], s['cts_seconds']) for s in sessions}) == 1,
            'Inconsistent targets or CTS windows')
    require(not (ledger or legs or ratchets) and entries, 'Unmatched trades or empty study')
    return entries, checkpoints, targets, sessions

def auc(hits, misses):
    """Probability that a hit outranks a miss, with half credit for ties."""
    if not hits or not misses:
        return None
    low = sorted(misses)
    return sum(bisect_left(low, x)+bisect_right(low, x) for x in hits)/(2*len(hits)*len(low))


def compare(pairs, metric, split):
    # Choose direction and the weak quartile on earlier dates only. No threshold sweep.
    earlier, later = [], []
    counts = defaultdict(int)
    values = {'hit': [], 'miss': []}
    for x, y in pairs:
        group = 'early' if y['date'] < split else 'late'
        counts[group, y['label']] += 1
        value = x.get(metric)
        if value is not None:
            values[y['label']].append(value)
            (earlier if group == 'early' else later).append((value, y))

    def by_label(data, label):
        return [v for v, r in data if r['label'] == label]

    def middle(xs):
        return median(xs) if xs else None

    report = dict(metric=metric, hit_median=middle(values['hit']), miss_median=middle(values['miss']))
    raw = []
    supported = True
    for period, rows in [('early', earlier), ('late', later)]:
        for label in ('hit', 'miss'):
            observed = by_label(rows, label)
            report[f'{period}_{label}_n'] = len(observed)
            report[f'{period}_{label}_median'] = middle(observed)
            available = counts[period, label]
            report[f'{period}_{label}_coverage'] = ratio(len(observed), available)
            dates = {r['date'] for _, r in rows if r['label'] == label}
            supported &= len(observed) >= 5 and len(dates) >= 3 and len(observed) >= .8*available
        raw.append(auc(by_label(rows, 'hit'), by_label(rows, 'miss')))
    report['supported'] = supported
    if raw[0] is None or raw[0] == .5:
        return report
    sign = 1 if raw[0] > .5 else -1
    report['hit_direction'] = 'high' if sign == 1 else 'low'
    report['early_auc'] = max(raw[0], 1-raw[0])
    if raw[1] is not None:
        report['late_auc'] = raw[1] if sign == 1 else 1-raw[1]
        report['weaker_auc'] = min(report['early_auc'], report['late_auc'])
    # Equal weight per mixed group. This diagnoses instrument, session and rule
    # composition effects, separate from the chronological validation above.
    for field in ('recording', 'entry_rule', 'premium_band'):
        strata = defaultdict(lambda: ([], []))
        for value, target in earlier + later:
            strata[target[field]][target['label'] == 'miss'].append(sign*value)
        scores = [auc(*pair) for pair in strata.values() if all(pair)]
        report[f'within_{field}_groups'] = len(scores)
        report[f'within_{field}_auc'] = ratio(sum(scores), len(scores))
    cutoff = sorted(sign*v for v, _ in earlier)[(len(earlier)-1)//4]
    report['weak_if'] = '<=' if sign == 1 else '>='
    report['cutoff'] = sign*cutoff
    for period, rows in [('early', earlier), ('late', later)]:
        flagged = [r for v, r in rows if sign*v <= cutoff]
        lost = sum(r['label'] == 'miss' for r in flagged)
        report.update({f'{period}_flagged': len(flagged), f'{period}_flagged_misses': lost,
                       f'{period}_flagged_hits': len(flagged)-lost,
                       f'{period}_flagged_slow_tp2': sum(r['slow_tp2'] for r in flagged),
                       f'{period}_miss_rate_flagged': ratio(lost, len(flagged)),
                       f'{period}_miss_rate_base': ratio(len(by_label(rows, 'miss')), len(rows)),
                       f'{period}_flagged_net_pts': sum(r['net_pts'] for r in flagged)})
    return report


def cohort(rows):
    return dict(n=len(rows), hits=sum(r['label'] == 'hit' for r in rows),
                misses=sum(r['label'] == 'miss' for r in rows),
                slow_tp2=sum(r['slow_tp2'] for r in rows),
                net_losses=sum(r['net_pts'] < 0 for r in rows),
                fixed_pts=sum(r['fixed_pts'] for r in rows),
                net_pts=sum(r['net_pts'] for r in rows),
                loss_pts=sum(min(r['net_pts'], 0.) for r in rows))


def reports(entries, checkpoints, targets, sessions):
    dates = sorted({s['last_tick'][:10] for s in sessions})
    split = dates[min(2*len(dates)//3, len(dates)-1)]
    indexed = {(r['recording'], r['position_id']): r for r in targets}
    require(len(indexed) == len(entries) == len(targets), 'Ambiguous positions')
    data = defaultdict(list)
    for x in entries + checkpoints:
        y = indexed[x['recording'], x['position_id']]
        if y['label'] != 'censored':
            data[x.get('seconds', 0)].append((x, y))
    scores, summary, rules = [], [], []
    for seconds in (0, *CHECKPOINTS):
        sample = data[seconds]
        features = sorted(set().union(*(x.keys() for x, _ in sample))
                          - set(KEY) - {'asof_tick', 'seconds', 'usable'})
        for group, first in (('all', None), ('first', 'True'), ('later', 'False')):
            pairs = [(x, y) for x, y in sample if first is None or x['first_trade'] == first]
            valid = [(x, y) for x, y in pairs if x.get('usable', True)]
            header = dict(group=group, seconds=seconds, late_from=split)
            for period in ('all', 'early', 'late'):
                def include(r):
                    return period == 'all' or (r['date'] < split) == (period == 'early')
                rows = [y for x, y in valid if include(y)]
                summary.append(dict(**header, period=period, **cohort(rows),
                                    unavailable=sum(include(y) and not x.get('usable', True) for x, y in pairs)))
                if seconds == 0:
                    for rule in sorted({y['entry_rule'] for y in rows}):
                        rules.append(dict(**header, period=period, entry_rule=rule,
                                          **cohort([y for y in rows if y['entry_rule'] == rule])))
            if valid:
                metrics = [compare(valid, field, split) for field in features]
                metrics.sort(key=lambda r: (r['supported'], r.get('weaker_auc', 0)), reverse=True)
                scores.extend(dict(**header, **row) for row in metrics)
    return dict(entry=entries, checkpoints=checkpoints, outcomes=targets, cohorts=summary,
                separation=scores, entry_rules=rules, sessions=sessions)


def package(path, tables, manifest):
    path.parent.mkdir(exist_ok=True, parents=True)
    temp = path.with_suffix('.tmp')
    with ZipFile(temp, 'w', ZIP_DEFLATED) as z:
        z.writestr('study.json', json.dumps(manifest, indent=2, allow_nan=False))
        for name, rows in tables.items():
            out = StringIO(newline='')
            columns = list(dict.fromkeys(k for r in rows for k in r))
            writer = csv.DictWriter(out, fieldnames=columns or list(KEY))
            writer.writeheader()
            writer.writerows(rows)
            z.writestr(name+'.csv', out.getvalue().encode('utf-8-sig'))
    temp.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--side', choices=list(SOURCES), default='PE')
    parser.add_argument('--archive', type=Path, help='Completed GateB35A or GateB33 analysis ZIP')
    parser.add_argument('--policy', choices=['R0', 'R1', 'conditional', 'first_r0', 'conditional_075'])
    parser.add_argument('--output', type=Path, help='Directory for new evidence ZIPs')
    args = parser.parse_args()
    source, name, default_policy = SOURCES[args.side]
    archive = args.archive or max(source.glob('*/'+name), default=None)
    if not archive or not archive.is_file():
        parser.error('No completed batch. Specify --archive and keep its workbooks and source CSVs.')
    policy = args.policy or default_policy
    print(f'Using {archive} | {args.side} {policy}', flush=True)
    tables = reports(*collect(archive, args.side, policy))
    manifest = dict(side=args.side, policy=policy, source=str(archive), sha256=file_hash(archive),
                    checkpoints_s=CHECKPOINTS, lookbacks_s=LOOKBACKS, max_age_s=MAX_AGE,
                    late_from=tables['cohorts'][0]['late_from'], code_sha256=file_hash(Path(__file__)),
                    censored=sum(r['label'] == 'censored' for r in tables['outcomes']))
    output = args.output or source.parent/'GateB35B'
    path = output / f'GateB35B_{args.side}_{policy}_{archive.parent.name}.zip'
    package(path, tables, manifest)
    print(tables['cohorts'][0], 'censored', manifest['censored'])
    print(f'Saved {path}')


if __name__ == '__main__':
    main()
