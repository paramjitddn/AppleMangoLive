"""CSV-controlled entry-state metric exits. No timer or price-loss cap."""
import csv
import hashlib
import math
from pathlib import Path
from myQuant.utils.config_helper import resolve_empirical_avoid_rules_csv_path

LEGACY_HEADERS = ('enabled', 'exit_rule_id', 'applies_to_entry_rule', 'entry_atr_slope_max', 'atr_relative_delta5_max', 'trigger', 'entry_atr_max', 'momentum_quality_min')
HEADERS = LEGACY_HEADERS + (
    'entry_ema_gap_over_atr_min',
    'entry_ema_fast_slope_points_max',
    'entry_ema_slow_slope_points_max',
    'current_ema_gap_over_atr_max',
    'current_atr_to_entry_atr_min',
)

PREENTRY_HEADERS = HEADERS + ('entry_atr_to_median_180s_max',)

ENTRY_GUARD_FIELDS = (
    'entry_atr_to_median_180s_max',
    'entry_atr_slope_max',
    'atr_relative_delta5_max',
    'entry_atr_max',
    'momentum_quality_min',
    'entry_ema_gap_over_atr_min',
    'entry_ema_fast_slope_points_max',
    'entry_ema_slow_slope_points_max',
)
LIVE_TRIGGER_FIELDS = (
    'current_ema_gap_over_atr_max',
    'current_atr_to_entry_atr_min',
)

def rules_path(config):
    cfg = config.get('empirical_entry_permission') or {}
    return resolve_empirical_avoid_rules_csv_path(cfg.get('avoid_rules_csv_path')).parent / 'ExitRules.csv'

def number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError):
        return None

def load(config):
    path = rules_path(config)
    if not path.exists():
        return []
    rows = []
    seen = set()
    with path.open(encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        schema = tuple(reader.fieldnames or ())
        if schema not in {LEGACY_HEADERS, HEADERS, PREENTRY_HEADERS}:
            raise ValueError(f'Unsupported metric ExitRules schema: {path}')
        for row in reader:
            enabled = row['enabled'].strip().upper()
            if enabled not in {'TRUE', 'FALSE'}:
                raise ValueError('ExitRules enabled must be TRUE or FALSE')
            if enabled == 'FALSE':
                continue
            if not row['exit_rule_id'] or row['exit_rule_id'] in seen:
                raise ValueError('ExitRules ids must be nonempty and unique')
            seen.add(row['exit_rule_id'])
            if row['trigger'] not in {
                'NEGATIVE_EMA_PRE_TP1',
                'NEGATIVE_EMA_GAP_ATR_EXPANSION_PRE_TP1',
            }:
                raise ValueError('Unsupported metric exit trigger')
            for key in ENTRY_GUARD_FIELDS + LIVE_TRIGGER_FIELDS:
                raw = (row.get(key) or '').strip()
                row[key] = number(raw) if raw else None
                if raw and row[key] is None:
                    raise ValueError(f'Invalid ExitRules bound: {key}')
            if not any(row[k] is not None for k in ENTRY_GUARD_FIELDS):
                raise ValueError('Metric exit must have an entry guard')
            if row['trigger'] == 'NEGATIVE_EMA_GAP_ATR_EXPANSION_PRE_TP1':
                if not all(row[k] is not None for k in LIVE_TRIGGER_FIELDS):
                    raise ValueError(
                        'Gap/ATR expansion exit requires both live trigger bounds'
                    )
                if row['current_ema_gap_over_atr_max'] >= 0:
                    raise ValueError(
                        'current_ema_gap_over_atr_max must be negative'
                    )
                if row['current_atr_to_entry_atr_min'] <= 0:
                    raise ValueError(
                        'current_atr_to_entry_atr_min must be positive'
                    )
            row['csv_sha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
            row['csv_path'] = str(path)
            rows.append(row)
    return rows

def arm(rules, telemetry):
    rule_id = telemetry.get('matched_entry_rule_id') or telemetry.get('rule_id')
    specs = (
        ('entry_atr_to_median_180s_max', 'entry_atr_to_median_180s', False),
        ('entry_atr_slope_max', 'entry_atr_slope', False),
        ('atr_relative_delta5_max', 'atr_relative_delta5', False),
        ('entry_atr_max', 'entry_atr', False),
        ('momentum_quality_min', 'momentum_quality', True),
        ('entry_ema_gap_over_atr_min', 'entry_ema_gap_over_atr', True),
        ('entry_ema_fast_slope_points_max', 'entry_ema_fast_slope_points', False),
        ('entry_ema_slow_slope_points_max', 'entry_ema_slow_slope_points', False),
    )
    armed = []
    for rule in rules:
        if rule['applies_to_entry_rule'] != rule_id:
            continue
        for bound, field, is_min in specs:
            limit = rule[bound]
            if limit is None:
                continue
            value = number(telemetry.get(field))
            if value is None or (value < limit if is_min else value >= limit):
                break
        else:
            armed.append(rule['exit_rule_id'])
    return armed

def trigger(rules, state, position, tick, price, live_metrics=None):
    if position is None or not state.get('metric_exit_rule_ids'):
        return None
    tp = list(getattr(position, 'tp_executed', []) or [])
    # Option C: only completed TP1 execution ends this rule's eligibility.
    # Derive the audit marker from execution state, replacing any legacy
    # price-touch latch. A request or partial TP1 fill is not completion.
    state['metric_exit_tp1_seen'] = bool(tp and tp[0])
    if state.get('metric_exit_tp1_seen'):
        return None
    live_metrics = live_metrics or {}
    for rule in rules:
        if rule['exit_rule_id'] not in state['metric_exit_rule_ids']:
            continue
        if rule['trigger'] == 'NEGATIVE_EMA_PRE_TP1':
            fast = number(tick.get('fast_ema'))
            slow = number(tick.get('slow_ema'))
            if fast is not None and slow is not None and fast < slow:
                return rule['exit_rule_id']
            continue

        # This stricter research exit requires a bearish slope on both EMAs,
        # a negative EMA gap beyond the configured ATR multiple, and ATR
        # expansion relative to the entry snapshot. Missing data never fires.
        fast_slope = number(live_metrics.get('exit_ema_fast_slope_points'))
        slow_slope = number(live_metrics.get('exit_ema_slow_slope_points'))
        gap = number(live_metrics.get('exit_ema_gap'))
        current_atr = number(live_metrics.get('exit_atr'))
        if current_atr is None:
            current_atr = number(tick.get('atr'))
        entry_atr = number(state.get('entry_atr'))
        if (
            fast_slope is None
            or slow_slope is None
            or gap is None
            or current_atr is None
            or current_atr <= 0
            or entry_atr is None
            or entry_atr <= 0
        ):
            continue
        gap_over_atr = gap / current_atr
        atr_to_entry_atr = current_atr / entry_atr
        if (
            fast_slope < 0
            and slow_slope < 0
            and gap_over_atr < rule['current_ema_gap_over_atr_max']
            and atr_to_entry_atr >= rule['current_atr_to_entry_atr_min']
        ):
            return rule['exit_rule_id']
    return None
