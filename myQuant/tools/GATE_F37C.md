# Gate F3.7C — APPLE recovery sizing

This is a sequential FILE_PAPER study in AppleMango. No GUI, defaults, strategy or live execution code is changed.

## Running locally

Use PowerShell from the project root. The first command below starts a fresh run.

```powershell
Set-Location -LiteralPath "C:\Users\user\projects\AppleMango"
python -B -m myQuant.tools.gate_f37c
```

Press Ctrl+C once and wait for the current recording to finish and save. After a pause or a power interruption use the following command from the same project root.

```powershell
python -B -m myQuant.tools.gate_f37c --resume-latest
```

A second interrupt can end the active replay before it saves. Only verified, complete sessions are reused. A partial session restarts from its beginning. The latest unfinished dated folder is selected. If no unfinished run exists the command exits without starting one. Use `--resume "path-to-dated-run"` to select a specific folder. Use `--check` alone to verify baseline evidence and estimate work without creating a run.

Keep the source CSVs, earlier gate archives, original session checkpoints, active run workbooks and rules in place. Changes to code, inputs, rules or settings can invalidate resume. One batch should own a given run directory at a time.

## What changes

All cases use the F36C PARENT protection, repeat guards, APPLE vetoes, two-lot first-trade ceiling, ₹300,000 ordinary capital, ₹15,000 starting daily limit, ₹30,000 per-trade ceiling, existing exits and one-point sizing buffer. The existing ₹100,000 special reserve stays available only to eligible Zone A positions. These APPLE recoveries always stay in C. Their estimated loss is capped by the smaller of the remaining risk budget and ₹15,000.

| Case | Non-first qualifying APPLE Zone C fraction of ordinary lots |
|---|---|
| F37-Base | Reuse F3.6C at 50% |
| F37-A | 75% |
| F37-B | 100% with Zone C ceiling |
| F37-C | Same as B except the specified higher-efficiency subgroup stays at 50% |

The criteria use the frozen F3.2 observation settings and the shared causal recovery functions. The 30-second rise must reach 5 ATR. Recovery efficiency of at least 12.5% qualifies with sufficient observation history. Lower efficiency requires at least three qualifying observations at 8–12 seconds before entry and a false exhaustion flag. C retains half sizing only within higher-efficiency recovery when the entry premium is at least ₹300, three-observation ATR slope is negative and the last price before the decision is below the last quote at or before ten seconds earlier. Insufficient evidence cannot trigger an increase. Positions outside the screen retain their existing policy. Quantities are whole lots.

## Evidence and reuse

The pinned F36C archive supplies five sessions. The other 175 follow the pinned F35-C manifest to their verified source checkpoints. This reproduces 1,006 positions and 52 candidates in 40 recordings, including the five restricted candidates. A candidate can already be at the ceiling. The planner compares effective lot counts along the entire observed path and checks again after each replay. A different allocation triggers a full recording replay. Changes in realised P&L can then affect later entries. The initial estimate is 72 new sessions over 39 recordings. No parallel worker pool is started.

The default output is `Desktop\BotResults\GateF37C\<run>\GateF37C_analysis.zip`. It contains the plan and analysis CSVs. The workbooks and per-session checkpoint files stay in the dated folder.

- `overall.csv` and `comparison.csv` show whole-session results, original recovery groups, and matched winners. The original 52 are fixed by baseline decision, independent of the proposed sizing. The other group in comparison includes any downstream and replacement trades. The restricted group is separate from the other higher-efficiency entries.
- `sessions.csv` identifies the evidence origin. Inherited session fields describe the physical source. `paired_sessions.csv` compares permissions, exit paths and net results.
- `apple_recoveries.csv` contains metrics for non-first APPLE positions, requested C fractions and actual lots. `measurement_ns` covers only the research calculation on measured replays. Shared rows inherit the source timing. The workbook configuration retains the 50% default. Use the study rows for the individual sizing overlays.
- `matched_positions.csv`, `replacement_entries.csv`, `positions.csv` and `exit_legs.csv` retain position and partial-sale evidence. Equal-leg points are reported separately from quantity-weighted points and net rupees. Premium turnover and accumulated estimated risk sum the amounts across successive entries.

The study does not estimate live fills or broker latency.
