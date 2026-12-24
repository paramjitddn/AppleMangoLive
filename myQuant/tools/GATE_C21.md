# Gate C2.1 offline replay

In Windows PowerShell, start a new batch from AppleMango.

```powershell
Set-Location -LiteralPath "C:\Users\user\projects\AppleMango"
python -B -m myQuant.tools.gate_c21 --check
python -B -m myQuant.tools.gate_c21
```

The check reads the input recordings and reference evidence. It creates no run.
Use Ctrl+C once and let the process exit before resuming. In a new PowerShell
window, change to AppleMango again, then run

```powershell
python -B -m myQuant.tools.gate_c21 --resume-latest
```

The latest unfinished run inherits its original scope. Use `--resume "full path to dated run"`
to select a specific one. Repeat a custom `--output` when using the shortcut.
Only a verified session JSON and its matching workbook count as complete.
A partial session replays from the beginning, including after power loss.
Keep the archived C1.3 run in place. Do not start two processes on the same folder.
Changed settings, code, tick files, rule files or saved evidence stop the resume.
The optional `--fresh-baseline` launches a new batch that regenerates all Astra R0 sessions.
Use `--dec14-only` for just the two diagnostic files.

## Frozen scope

Each file has its own FILE_PAPER engine. CE and PE use independent histories,
capital and risk limits. The 149 Astra files use INR 300,000. The two Dec 14
recordings use INR 100,000 and are reported separately. The 5% daily cap,
10% per-trade cap, two-lot first entry, ratchet at entry after TP1 and other
C1.3 settings stay fixed. At entry 200 the BSL remains 188. Sizing uses
187 plus estimated round-trip charges. Realized losses can still exceed the estimate.

| Case | Only changes from the reference |
| --- | --- |
| R0 | Existing C1.3 one-point policy |
| R1 | For the Apple tight-gap history rule alone, use the average adverse points of the last five completed positions |
| R2 | Remove the P149L weak-near-high veto only when both EMA gap delta5 and relative ATR delta5 are finite and strictly positive |
| R3 | R1 and R2 together |
| R4 | R3 plus CE upper-range EMA fade R115 as WARN_ONLY. PE reuses R3 exactly |

R1 assigns each closed position one observation. Sum gross P&L over all sales,
divide by the original quantity, take the loss magnitude or zero for a win,
then average the available observations. No history stays missing. Partial
sales alone never update this metric. Fees still reduce net results and risk
headroom. All other vetoes, including high ATR rise30, keep their priority.
The source EntryRules and AvoidRules CSVs stay unchanged.

## Reading the results

Each dated folder under `Desktop\BotResults\GateC21` contains `GateC21_analysis.zip`.
Share the ZIP. It contains the plan and CSVs, excluding bulky workbooks.

- `summary.csv` separates cohort, side and first/later/all positions. Gross loss
  points are negative. Position points weight the actual partial sales by quantity.
  Loss bands use gross point magnitude with inclusive lower bounds and exclusive upper bounds.
- `comparison.csv` measures each case versus R0 and isolates R3 versus each
  component and R4 versus R3. Slow TP2 means more than 10 seconds after TP1.
  A retained winner must start on the same recording and engine tick.
  The best-day check removes the largest positive daily change from the INR delta.
- `trade_changes.csv` includes matched, added, missing and resized positions.
  An overlapping position is indicated only if it was still open strictly past
  the other entry timestamp. An absent entry alone does not establish a veto.
- `sessions.csv` includes flat recordings. Each variant also has per-position
  points, entry sizing, ratchet, exit legs and session evidence.
- `R1` through `R4` include `rule_decisions.csv` for the two entry families under
  study. Original and actual blocks compare the same frozen inputs on that
  variant's path, including competing vetoes. Compare actual entries to R0
  separately because earlier trades change subsequent opportunities.
- `origin` identifies a new replay, a C1.3 workbook reference, or the R3 PE alias.
  The R4 PE row is a reporting duplicate. Do not pool it as independent evidence.
