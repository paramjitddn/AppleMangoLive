from pathlib import Path

import numpy as np
import pandas as pd


ROOT = Path('.codex_parent_analysis')
ACTUAL_DIR = ROOT / 'parent1ema1520_actual'
PROJECTION_FILE = ROOT / 'parent1green_expanded' / 'positions.csv'
OUT = ACTUAL_DIR / 'slice_analysis'
OUT.mkdir(parents=True, exist_ok=True)


def stats(df: pd.DataFrame) -> dict:
    gp = df['gross_points'].sum()
    win = df.loc[df.gross_points > 0, 'gross_points'].sum()
    loss = df.loc[df.gross_points < 0, 'gross_points'].sum()
    monthly = df.groupby('month').gross_points.sum()
    return {
        'n': len(df),
        'gross_points': gp,
        'winner_points': win,
        'loss_points': loss,
        'point_pf': np.inf if loss == 0 and win > 0 else (win / -loss if loss < 0 else np.nan),
        'win_pct': 100 * (df.gross_points > 0).mean() if len(df) else np.nan,
        'loss_le_5_n': int((df.gross_points <= -5).sum()),
        'loss_le_5_pct': 100 * (df.gross_points <= -5).mean() if len(df) else np.nan,
        'positive_months': int((monthly > 0).sum()),
        'worst_month_points': monthly.min() if len(monthly) else np.nan,
    }


p = pd.read_csv(ACTUAL_DIR / 'positions.csv', parse_dates=['entry_time', 'exit_time'])
p['minute_of_day'] = p.entry_time.dt.hour * 60 + p.entry_time.dt.minute
p['time_label'] = p.entry_time.dt.strftime('%H:%M')
p['is_repeat'] = ~p.d_is_first_entry.astype(bool)

# Exact broad-run projection mask used to propose this stack.
proj = pd.read_csv(PROJECTION_FILE, parse_dates=['entry_time', 'exit_time'])
mask = (
    proj.d_entry_ema_gap_signed.ge(.15) & proj.d_entry_ema_gap_signed.lt(.225)
    & proj.d_adverse_points_recent_high.ge(3) & proj.d_adverse_points_recent_high.lt(13)
    & proj.d_adverse_points_session_high.ge(5) & proj.d_adverse_points_session_high.lt(15)
    & proj.d_green_ticks.ge(6)
    & proj.d_momentum_delta_last3.ge(0) & proj.d_momentum_delta_last3.lt(30)
)
proj = proj.loc[mask].copy()

comparison = []
for label, df in [('broad_run_projection', proj), ('serial_replay_actual', p)]:
    for month, g in [('ALL', df)] + list(df.groupby('month')):
        comparison.append({'source': label, 'month': month, **stats(g)})
pd.DataFrame(comparison).to_csv(OUT / 'projection_vs_actual.csv', index=False)


metric_bins = {
    'd_entry_ema_gap_signed': [-np.inf, .15, .175, .20, .225, np.inf],
    'd_adverse_points_recent_high': [-np.inf, 3, 5, 7, 9, 11, 13, np.inf],
    'd_adverse_points_session_high': [-np.inf, 5, 7, 9, 11, 13, 15, np.inf],
    'd_green_ticks': [-np.inf, 6, 10, 15, 20, 30, np.inf],
    'd_momentum_delta_last3': [-np.inf, 0, 5, 10, 15, 20, 25, 30, np.inf],
    'd_entry_atr_slope': [-np.inf, -.05, -.02, 0, .02, .05, np.inf],
    'd_entry_atr': [-np.inf, .15, .2, .25, .3, .4, np.inf],
    'd_ema_gap_slope_points': [-np.inf, -.05, -.02, 0, .02, .05, np.inf],
    'd_adverse_recent_velocity': [-np.inf, -40, -20, 0, 20, 40, np.inf],
    'd_seconds_since_last_entry': [-np.inf, 0, 20, 40, 70, 120, 300, 600, np.inf],
    'minute_of_day': [-np.inf, 570, 630, 690, 750, 810, 870, 930, np.inf],
}

slice_rows = []
for metric, bins in metric_bins.items():
    labels = pd.cut(p[metric], bins=bins, right=False, duplicates='drop')
    for label, g in p.groupby(labels, observed=True):
        slice_rows.append({'metric': metric, 'slice': str(label), **stats(g)})
for metric in ['side', 'd_is_first_entry']:
    for label, g in p.groupby(metric, dropna=False):
        slice_rows.append({'metric': metric, 'slice': str(label), **stats(g)})
slices = pd.DataFrame(slice_rows)
slices['loss_share_pct'] = 100 * slices.loss_points / p.loc[p.gross_points < 0, 'gross_points'].sum()
slices.to_csv(OUT / 'metric_slices.csv', index=False)

# Every large loss with decision-time diagnostics.
ll_cols = [
    'source_file', 'position_id', 'entry_time', 'side', 'gross_points', 'exit_path',
    'd_entry_ema_gap_signed', 'd_adverse_points_recent_high',
    'd_adverse_points_session_high', 'd_green_ticks', 'd_momentum_delta_last3',
    'd_entry_atr', 'd_entry_atr_slope', 'd_ema_gap_slope_points',
    'd_adverse_recent_velocity', 'd_seconds_since_last_entry', 'd_is_first_entry',
]
p.loc[p.gross_points <= -5, ll_cols].sort_values('gross_points').to_csv(OUT / 'large_losses.csv', index=False)

# One-sided avoid candidates. Cut points are empirical quantiles, rounded for readable rules.
numeric_metrics = list(metric_bins)
avoid_rows = []
total = stats(p)
for metric in numeric_metrics:
    x = p[metric].dropna()
    if x.nunique() < 5:
        continue
    cuts = np.unique(np.round(x.quantile(np.linspace(.1, .9, 17)).to_numpy(), 4))
    for cut in cuts:
        for direction in ('low', 'high'):
            avoided = p[p[metric].le(cut)] if direction == 'low' else p[p[metric].ge(cut)]
            kept = p.drop(avoided.index)
            if len(avoided) < 10 or len(kept) < 120:
                continue
            a, k = stats(avoided), stats(kept)
            avoid_rows.append({
                'metric': metric, 'avoid': f'<= {cut:g}' if direction == 'low' else f'>= {cut:g}',
                'avoided_n': a['n'], 'avoided_points': a['gross_points'],
                'avoided_loss_points': a['loss_points'], 'avoided_loss_le_5_n': a['loss_le_5_n'],
                'kept_n': k['n'], 'kept_points': k['gross_points'], 'kept_pf': k['point_pf'],
                'kept_loss_le_5_n': k['loss_le_5_n'], 'kept_positive_months': k['positive_months'],
                'kept_worst_month_points': k['worst_month_points'],
                'points_retained_pct': 100 * k['gross_points'] / total['gross_points'],
            })
avoids = pd.DataFrame(avoid_rows)
avoids['useful'] = (
    (avoids.avoided_points <= 0)
    & (avoids.kept_positive_months == 5)
    & (avoids.kept_points >= total['gross_points'])
)
avoids.sort_values(
    ['useful', 'kept_loss_le_5_n', 'kept_pf', 'kept_points'],
    ascending=[False, True, False, False],
).to_csv(OUT / 'one_sided_avoid_candidates.csv', index=False)

# Month x core metrics, for robustness rather than pooled-only selection.
month_rows = []
for metric, bins in metric_bins.items():
    labels = pd.cut(p[metric], bins=bins, right=False, duplicates='drop')
    for (month, label), g in p.groupby(['month', labels], observed=True):
        month_rows.append({'month': month, 'metric': metric, 'slice': str(label), **stats(g)})
pd.DataFrame(month_rows).to_csv(OUT / 'monthly_metric_slices.csv', index=False)

# Exploratory two-condition loss pockets. These are diagnostics, not automatically
# recommended rules; the month test guards against a pooled-only illusion.
atoms = []
for metric, bins in metric_bins.items():
    labels = pd.cut(p[metric], bins=bins, right=False, duplicates='drop')
    for label in labels.dropna().unique():
        atoms.append((metric, str(label), labels.eq(label)))
atoms.extend([
    ('d_is_first_entry', 'False', ~p.d_is_first_entry.astype(bool)),
    ('d_is_first_entry', 'True', p.d_is_first_entry.astype(bool)),
])
pair_rows = []
for i, (m1, s1, b1) in enumerate(atoms):
    for m2, s2, b2 in atoms[i + 1:]:
        if m1 == m2:
            continue
        avoided = p[b1 & b2]
        if len(avoided) < 5 or len(avoided) > 60 or not (avoided.gross_points <= -5).any():
            continue
        kept = p.drop(avoided.index)
        a, k = stats(avoided), stats(kept)
        pair_rows.append({
            'condition_1': f'{m1} {s1}', 'condition_2': f'{m2} {s2}',
            'avoided_n': a['n'], 'avoided_points': a['gross_points'],
            'avoided_winner_points': a['winner_points'], 'avoided_loss_points': a['loss_points'],
            'avoided_loss_le_5_n': a['loss_le_5_n'],
            'kept_n': k['n'], 'kept_points': k['gross_points'], 'kept_pf': k['point_pf'],
            'kept_loss_le_5_n': k['loss_le_5_n'], 'kept_positive_months': k['positive_months'],
            'kept_worst_month_points': k['worst_month_points'],
        })
pairs = pd.DataFrame(pair_rows)
if len(pairs):
    pairs.sort_values(
        ['avoided_loss_le_5_n', 'avoided_points', 'avoided_n'],
        ascending=[False, True, True],
    ).to_csv(OUT / 'two_condition_loss_pockets.csv', index=False)

print(pd.DataFrame(comparison).to_string(index=False))
print('\nLARGE LOSSES')
print(p.loc[p.gross_points <= -5, ll_cols].sort_values('gross_points').to_string(index=False))
print('\nTOP USEFUL ONE-SIDED AVOIDS')
print(avoids.loc[avoids.useful].sort_values(['kept_loss_le_5_n', 'kept_pf'], ascending=[True, False]).head(20).to_string(index=False))
print('\nMOST NEGATIVE FIXED SLICES (N>=10)')
print(slices.loc[slices.n.ge(10)].sort_values('gross_points').head(25).to_string(index=False))
if len(pairs):
    print('\nTOP TWO-CONDITION LOSS POCKETS')
    print(pairs.loc[(pairs.kept_positive_months == 5) & (pairs.avoided_points <= 0)]
          .sort_values(['avoided_loss_le_5_n', 'avoided_points'], ascending=[False, True])
          .head(25).to_string(index=False))

exact_rules = {
    'recent_high >= 11': p.d_adverse_points_recent_high.ge(11),
    'session [11,13) AND ATR [.30,.40)': (
        p.d_adverse_points_session_high.between(11, 13, inclusive='left')
        & p.d_entry_atr.between(.30, .40, inclusive='left')
    ),
    'session [11,13) AND ATR [.24,.40)': (
        p.d_adverse_points_session_high.between(11, 13, inclusive='left')
        & p.d_entry_atr.between(.24, .40, inclusive='left')
    ),
    'session [11,13) AND EMA-gap-slope >= .08': (
        p.d_adverse_points_session_high.between(11, 13, inclusive='left')
        & p.d_ema_gap_slope_points.ge(.08)
    ),
    'session [11,13) AND repeat AND EMA-gap-slope >= .08': (
        p.d_adverse_points_session_high.between(11, 13, inclusive='left')
        & ~p.d_is_first_entry.astype(bool)
        & p.d_ema_gap_slope_points.ge(.08)
    ),
}
exact_rows = []
for name, avoided_mask in exact_rules.items():
    avoided, kept = p[avoided_mask], p[~avoided_mask]
    a, k = stats(avoided), stats(kept)
    exact_rows.append({
        'rule': name, 'avoided_n': len(avoided), 'avoided_points': a['gross_points'],
        'avoided_winner_points': a['winner_points'], 'avoided_loss_points': a['loss_points'],
        'avoided_loss_le_5_n': a['loss_le_5_n'], 'kept_n': len(kept),
        'kept_points': k['gross_points'], 'kept_pf': k['point_pf'],
        'kept_loss_le_5_n': k['loss_le_5_n'], 'kept_positive_months': k['positive_months'],
        'kept_worst_month_points': k['worst_month_points'],
        'kept_monthly': '; '.join(f'{m}={v:.3f}' for m, v in kept.groupby('month').gross_points.sum().items()),
    })
exact_df = pd.DataFrame(exact_rows)
exact_df.to_csv(OUT / 'exact_candidate_checks.csv', index=False)
print('\nEXACT CANDIDATE CHECKS')
print(exact_df.to_string(index=False))
