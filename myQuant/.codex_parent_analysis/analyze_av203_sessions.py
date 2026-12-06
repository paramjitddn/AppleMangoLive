from pathlib import Path

import numpy as np
import pandas as pd


ROOT = Path('.codex_parent_analysis')
NEW_DIR = ROOT / 'av203_actual'
OLD_DIR = ROOT / 'parent1ema1520_actual'
OUT = NEW_DIR / 'session_analysis'
OUT.mkdir(parents=True, exist_ok=True)


def stats(df: pd.DataFrame) -> dict:
    wins = df.loc[df.gross_points > 0, 'gross_points'].sum()
    losses = df.loc[df.gross_points < 0, 'gross_points'].sum()
    return {
        'positions': len(df),
        'winning_positions': int((df.gross_points > 0).sum()),
        'losing_positions': int((df.gross_points < 0).sum()),
        'flat_positions': int((df.gross_points == 0).sum()),
        'gross_points': df.gross_points.sum(),
        'winner_points': wins,
        'loss_points': losses,
        'point_pf': np.inf if losses == 0 and wins > 0 else (wins / -losses if losses < 0 else np.nan),
        'loss_lt_minus5_n': int((df.gross_points < -5).sum()),
        'loss_le_minus5_n': int((df.gross_points <= -5).sum()),
        'worst_position_points': df.gross_points.min() if len(df) else np.nan,
        'commission': df.commission.sum(),
        'net_pnl': df.net_pnl.sum(),
    }


def grouped(df: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    rows = []
    for key, g in df.groupby(keys, dropna=False):
        key = key if isinstance(key, tuple) else (key,)
        rows.append({**dict(zip(keys, key)), **stats(g)})
    return pd.DataFrame(rows)


p = pd.read_csv(NEW_DIR / 'positions.csv', parse_dates=['entry_time', 'exit_time'])
p['loss'] = p.gross_points < 0
p['entry_clock'] = p.entry_time.dt.strftime('%H:%M:%S')

sessions = grouped(p, ['source_file', 'date'])
sessions = sessions.sort_values(['losing_positions', 'loss_points'], ascending=[False, True])
sessions.to_csv(OUT / 'all_workbook_sessions.csv', index=False)
multi = sessions[sessions.losing_positions > 1].copy()
multi.to_csv(OUT / 'sessions_with_multiple_losses.csv', index=False)

multi_files = set(multi.source_file)
loss_cols = [
    'source_file', 'date', 'position_id', 'entry_time', 'entry_clock', 'side',
    'gross_points', 'exit_path', 'lots', 'd_is_first_entry',
    'd_entry_ema_gap_signed', 'd_adverse_points_recent_high',
    'd_adverse_points_session_high', 'd_green_ticks', 'd_momentum_delta_last3',
    'd_entry_atr', 'd_entry_atr_slope', 'd_ema_gap_slope_points',
    'd_adverse_recent_velocity', 'd_seconds_since_last_entry',
]
multi_losses = p[p.source_file.isin(multi_files) & p.loss][loss_cols].sort_values(
    ['source_file', 'entry_time']
)
multi_losses.to_csv(OUT / 'losses_in_multiple_loss_sessions.csv', index=False)

date_sessions = grouped(p, ['date']).sort_values(
    ['losing_positions', 'loss_points'], ascending=[False, True]
)
date_sessions.to_csv(OUT / 'all_dates.csv', index=False)
date_sessions[date_sessions.losing_positions > 1].to_csv(
    OUT / 'dates_with_multiple_losses.csv', index=False
)

all_losses = p[p.loss][loss_cols].sort_values('gross_points')
all_losses.to_csv(OUT / 'all_losing_positions.csv', index=False)
p[p.gross_points < -5][loss_cols].sort_values('gross_points').to_csv(
    OUT / 'losses_more_than_5_points.csv', index=False
)

# Comparison with the previous replay and the descriptive retained population.
old = pd.read_csv(OLD_DIR / 'positions.csv', parse_dates=['entry_time', 'exit_time'])
old['entry_clock'] = old.entry_time.dt.strftime('%H:%M:%S')
comparison_rows = []
for label, df in [('Parent1EMA1520', old), ('AV203', p)]:
    comparison_rows.append({'run': label, **stats(df)})
pd.DataFrame(comparison_rows).to_csv(OUT / 'run_comparison.csv', index=False)

month_rows = []
for label, df in [('Parent1EMA1520', old), ('AV203', p)]:
    for month, g in df.groupby('month'):
        month_rows.append({'run': label, 'month': month, **stats(g)})
pd.DataFrame(month_rows).to_csv(OUT / 'monthly_run_comparison.csv', index=False)

target_mask = (
    old.d_adverse_points_session_high.ge(11)
    & old.d_adverse_points_session_high.lt(13)
    & old.d_entry_atr.ge(.24)
    & old.d_entry_atr.lt(.40)
)
old_target = old[target_mask].copy()
old_target[loss_cols].sort_values(['source_file', 'entry_time']).to_csv(
    OUT / 'prior_run_targeted_slice.csv', index=False
)

# Aggregate the burden from sessions with clustered losses.
multi_population = p[p.source_file.isin(multi_files)]
burden = pd.DataFrame([
    {'population': 'all AV203 positions', **stats(p)},
    {'population': 'workbook sessions with >1 losing position', **stats(multi_population)},
    {'population': 'other workbook sessions', **stats(p[~p.source_file.isin(multi_files)])},
])
burden['share_of_all_loss_points_pct'] = 100 * burden.loss_points / stats(p)['loss_points']
burden.to_csv(OUT / 'clustered_loss_burden.csv', index=False)

# Observed-path session guards. Only losses from positions that have closed before
# the next entry are knowable; blocked outcomes do not update the policy state.
def simulate_guard(df: pd.DataFrame, *, max_losses=None, max_cumulative_loss=None):
    kept_indexes = []
    blocked_indexes = []
    for _, group in df.groupby('source_file'):
        loss_count = 0
        cumulative_loss = 0.0
        for idx, row in group.sort_values('entry_time').iterrows():
            triggered = (
                (max_losses is not None and loss_count >= max_losses)
                or (max_cumulative_loss is not None and cumulative_loss <= max_cumulative_loss)
            )
            if triggered:
                blocked_indexes.append(idx)
                continue
            kept_indexes.append(idx)
            if row.gross_points < 0:
                loss_count += 1
                cumulative_loss += row.gross_points
    return df.loc[kept_indexes], df.loc[blocked_indexes]


guard_rows = []
for label, kwargs in [
    ('No session guard', {}),
    ('Stop after 1 losing position', {'max_losses': 1}),
    ('Stop after 2 losing positions', {'max_losses': 2}),
    ('Stop after cumulative -3 points', {'max_cumulative_loss': -3}),
    ('Stop after cumulative -4 points', {'max_cumulative_loss': -4}),
    ('Stop after cumulative -5 points', {'max_cumulative_loss': -5}),
]:
    if kwargs:
        kept, blocked = simulate_guard(p, **kwargs)
    else:
        kept, blocked = p, p.iloc[0:0]
    ks, bs = stats(kept), stats(blocked)
    guard_rows.append({
        'policy': label, **{f'kept_{k}': v for k, v in ks.items()},
        'blocked_positions': len(blocked), 'blocked_points': bs['gross_points'],
        'blocked_winner_points': bs['winner_points'], 'blocked_loss_points': bs['loss_points'],
        'blocked_losing_positions': bs['losing_positions'],
    })
guards = pd.DataFrame(guard_rows)
guards.to_csv(OUT / 'observed_path_session_guards.csv', index=False)

first_loss_rows = []
first_loss_metrics = [
    'gross_points', 'd_entry_atr', 'd_entry_atr_slope', 'd_entry_ema_gap_signed',
    'd_adverse_points_recent_high', 'd_adverse_points_session_high',
    'd_green_ticks', 'd_momentum_delta_last3', 'd_adverse_recent_velocity',
]
for source_file, group in p.groupby('source_file'):
    losses = group[group.gross_points < 0].sort_values('entry_time')
    if not len(losses):
        continue
    row = losses.iloc[0]
    first_loss_rows.append({
        'source_file': source_file, 'loss_count': len(losses),
        'multiple_loss_session': len(losses) > 1,
        'first_loss_time': row.entry_clock,
        'first_loss_minute': row.entry_time.hour * 60 + row.entry_time.minute,
        **{metric: row[metric] for metric in first_loss_metrics},
    })
first_losses = pd.DataFrame(first_loss_rows)
first_losses.to_csv(OUT / 'first_loss_single_vs_multiple_sessions.csv', index=False)
first_loss_summary = first_losses.groupby('multiple_loss_session')[
    ['first_loss_minute'] + first_loss_metrics
].median().reset_index()
first_loss_summary.to_csv(OUT / 'first_loss_single_vs_multiple_summary.csv', index=False)

# Annotate loss order inside each workbook session.
ordered_loss_rows = []
for source_file, group in p.groupby('source_file'):
    loss_number = 0
    prior_loss_exit = None
    for _, row in group.sort_values('entry_time').iterrows():
        if row.gross_points >= 0:
            continue
        loss_number += 1
        item = row[loss_cols].to_dict()
        item['loss_number_in_session'] = loss_number
        item['minutes_since_prior_loss_exit'] = (
            (row.entry_time - prior_loss_exit).total_seconds() / 60
            if prior_loss_exit is not None else np.nan
        )
        ordered_loss_rows.append(item)
        prior_loss_exit = row.exit_time
pd.DataFrame(ordered_loss_rows).to_csv(OUT / 'loss_order_in_sessions.csv', index=False)

print('RUN COMPARISON')
print(pd.DataFrame(comparison_rows).to_string(index=False))
print('\nWORKBOOK SESSIONS WITH >1 LOSS')
print(multi.to_string(index=False))
print('\nLOSSES IN THOSE SESSIONS')
print(multi_losses.to_string(index=False))
print('\nDATES WITH >1 LOSS')
print(date_sessions[date_sessions.losing_positions > 1].to_string(index=False))
print('\nWORST LOSING POSITIONS')
print(all_losses.head(30).to_string(index=False))
print('\nPRIOR TARGETED SLICE')
print({'n': len(old_target), **stats(old_target)})
print(old_target[loss_cols].sort_values('gross_points').to_string(index=False))
print('\nCLUSTERED LOSS BURDEN')
print(burden.to_string(index=False))
print('\nOBSERVED-PATH SESSION GUARDS')
print(guards.to_string(index=False))
print('\nFIRST LOSS: SINGLE VS MULTIPLE-LOSS SESSIONS (MEDIANS)')
print(first_loss_summary.to_string(index=False))
