# Gate F3.4A · PARENT sizing and avoidance

Run in PowerShell from the AppleMango project. Only the research runner installs the two screens, on one protected FILE_PAPER strategy at a time. No GUI, broker login or live session is needed.

```powershell
Set-Location -LiteralPath 'C:\Users\user\projects\AppleMango'
python -B -m myQuant.tools.gate_f34a
```

- Use `--check` for an optional read-only archive check. Each real run also checks the inputs.
- To pause, press Ctrl+C **once** and wait for the active recording and checkpoint to finish. A hard stop can lose the current replay. An unfinished workbook alone cannot mark it complete.
- In the same project, run `python -B -m myQuant.tools.gate_f34a --resume-latest` to continue the newest unfinished run. It checks the stored plan, source and rules hashes, code, completed workbooks and evidence. If there is no unfinished run, it exits. Use `--resume "path to dated run"` to select an older run.
- Use one process at a time. Leave the input recordings, code, defaults, rules and archived Gate E1 and F1 results in place until completion.
- Results go to `Desktop\BotResults\GateF34A\<run>\`. Share `GateF34A_analysis.zip` after completion. Keep the dated folder for audit.

## Comparisons

| Policy | F3.3E | F3.3F |
| --- | --- | --- |
| F1_Z0 | Ordinary | Ordinary |
| F34A | Zone C | Zone C |
| F34B | Veto | Zone C |
| F34C | Veto | Veto |

The protected F1 zero-reserve configuration uses ₹300,000 of dummy capital, 5% daily loss limit, 10% per-trade ceiling, the existing two-lot first trade cap and one point of sizing reserve. Zone C halves ordinary lots rounded down, subject to the existing risk and fee checks. The first trade, other entry rules, APPLE protection and exits retain their normal policies.

The screens apply to otherwise permitted PARENT entries after the first fill, including fresh opportunities after a veto. Each decision sees only the available price history and strategy momentum scores through the decision tick.

- **F3.3E** requires a negative 180-second price change, time at or after 14:30 IST and zero change in the momentum score over three observations.
- **F3.3F** requires positive 180-second and 30-second changes, the last three momentum scores rising then flat, two consecutive upward price steps with a smaller last step, and a fitted 10-second price slope of at least 0.10 points per second. The fit starts with the last observation at or before the left boundary and excludes the decision tick.

## Reuse and interpretation

The frozen register in `gate_f34a_parent.csv` identifies 163 historical non-first PARENT fills in 93 recordings. Preflight rechecks tick prices, recording hashes and the two screens against the archived momentum changes. Historical outcomes are for reporting only. The full paper engine evaluates every new candidate, including replacement entries, without using this register to make trade decisions.

The 176 F1_Z0 sessions supply 977 archived fills. Their configuration predates the observation-only F3.2 field. Only that field is omitted when validating the old hash. Seven historical signals affect six recordings. Two have F1 checkpoints and four need an ordinary baseline replay. The 180 complete sessions per policy include these four. The other 31 supplementary recordings supply only unchanged historical PARENT observations and are excluded from whole-session P&L.

Expect approximately 17 new session replays. A path can be reused only when every observed PARENT action agrees, including vetoes and replacements. New opportunities can require another replay. Reused cases refer to the original evidence and do not duplicate workbooks.

- `overall.csv` separates all 180, the original 176 and the six affected sessions. `sessions.csv` records the source policy and realized drawdown.
- `comparison.csv` and `paired_sessions.csv` show changes against F1_Z0. Read avoided loss points alongside sacrificed wins, replacement points and the total change. Lost and added slow TP2 and profitable CTS2 trades are counted separately.
- `parent_preservation.csv` checks the original trades by recording and entry tick, including the 110 with positive 180-second and 30-second moves. It separates historical-only rows from the matched slow TP2, profitable CTS2 and material losses. A replacement cannot compensate for a missing original in this table.
- `parent_study.csv` follows the historical PARENT group plus replay changes. Use `parent_actions.csv`, `matched_positions.csv` and `replacement_entries.csv` to trace individual decisions. A new entry after a skipped opportunity is a session change, without an assumed one-to-one causal link.
- `points` and `delta_points` give each exit leg equal weight for comparison with the earlier study. In `positions.csv`, `gross_points` and `net_points` use actual filled quantities. Net rupees include the paper engine's charges. A smaller position can improve rupees without improving the price path.

This is a historical calibration comparison. The selected signals were investigated on these recordings, so the results need independent data before a change to the normal policy.
