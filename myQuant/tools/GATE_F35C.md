# Gate F3.5C — PARENT reserve sizing

Run in PowerShell from AppleMango. These commands use the historical FILE_PAPER engine and dummy capital only.

```powershell
Set-Location -LiteralPath 'C:\Users\user\projects\AppleMango'
python -B -m myQuant.tools.gate_f35c
```

The script verifies the sources and existing evidence before starting. Use `--check` for a read-only preflight. Allow about 41 minutes of engine time at the archived replay speed plus verification and packaging. Actual speed depends on the laptop. Use one process at a time.

Press Ctrl+C once to pause. Wait for the current session to be verified and saved. After an abrupt shutdown only the unfinished session needs repeating. Continue with the following command in the project folder.

```powershell
python -B -m myQuant.tools.gate_f35c --resume-latest
```

Resume selects the latest unfinished dated folder, checks its plan and validates existing checkpoints and workbooks. It exits when none is unfinished. Use `--resume "path to dated folder"` to select an older one. Keep the original archives, workbooks, input recordings, defaults, rules and code in place. The completed file is `Desktop\BotResults\GateF35C\<run>\GateF35C_analysis.zip`. Only the final ZIP marks completion.

## Comparison

All four policies use ₹300,000 ordinary capital, ₹100,000 additional premium capacity for existing Zone A rules, a ₹15,000 opening daily loss budget and a ₹30,000 per-trade ceiling. The existing first-trade cap, one-point sizing buffer, exits, APPLE protection, F3.3E/F vetoes and F3.4C repeated-quote protection apply throughout. Only subsequent permitted PARENT entries that can gain whole lots are candidates for additional sizing.

| Policy | PARENT treatment |
| --- | --- |
| F35-0 | Ordinary Zone B |
| F35-A | Allow the reserve on all eligible entries |
| F35-B | Withhold when momentum is repeatedly weak and the preceding 10-second fitted price slope is positive |
| F35-C | Withhold when momentum is repeatedly weak, price declined from 30 to 10 seconds before entry and then recovered through the preceding quote |

Weak momentum requires a current score below 50 and at least one score below 50 in the previous two distinct strategy observations. The price windows exclude the decision tick. Anchors use the latest observation at or before each boundary. A withheld top-up keeps ordinary sizing. F35-B falls back to ordinary sizing if the slope is undefined.

## Reuse and results

The baseline combines 174 verified funded F1 sessions with six protected exceptions from Gate F3.4A and Gate F3.4C, including the corrected 7 October CE recording. Those exceptions were originally recorded with zero reserve. Preflight checks that other Zone A entries have identical whole-lot ceilings with funding enabled. The 180 recordings include the 176 F1 recordings and four supplementary sessions. Matching original evidence stays in its source folder. The original policy and financial metadata remain visible in the session records.

Of 93 non-first PARENT trades, 42 can take extra lots across 34 recordings. The initial projection is 36 new engine replays because E20 and E170 require two different enlarged paths. Every replay evaluates fresh decisions chronologically. Sharing requires matching allocation decisions throughout the observed path, including new opportunities. The runner can schedule further work if a path diverges. The four policy rows for one recording represent alternatives on the same data.

- Start with `comparison.csv`. The session scope captures the effect on all later trades. The eligible_baseline scope tracks the original 42 by recording, tick, rule and price. Full-size retention requires the same final lot count as F35-A and the original outcome category.
- `overall.csv` reports aggregate P&L, charges, risk and reserve use. Reserve turnover sums repeated deployments. In `comparison.csv`, delta_risk sums changes in buffered loss estimates across positions.
- `parent_positions.csv` and `parent_decisions.csv` contain the pre-entry observations and sizing evidence. `positions.csv`, `matched_positions.csv`, `replacement_entries.csv`, `exit_legs.csv`, `sessions.csv` and `paired_sessions.csv` provide the audit trail. Equal-leg points are separate from quantity-weighted gross and net points.
- The candidates were selected on these recordings. The historical comparison measures engine behaviour and requires independent evidence before changing normal sizing.
