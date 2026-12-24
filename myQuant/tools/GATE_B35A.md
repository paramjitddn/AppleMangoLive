# Gate B3.5A | PE post-TP1 protection

Run from PowerShell in AppleMango. The first line is a PowerShell command. Each Python command runs separately.

```powershell
Set-Location -LiteralPath 'C:\Users\user\projects\AppleMango'
python -B -m myQuant.tools.gate_b35a --check
python -B -m myQuant.tools.gate_b35a
```

The default RA8 archive includes 64 PE recordings. The runner skips CE and replays every PE file independently under four policies for 256 full FILE_PAPER sessions. No order is sent. Each replay starts at ₹300,000 dummy capital with the existing 10% per-trade cap, 5% daily cap, two-lot first-entry cap and 12-point initial stop. The full strategy, trade history and charges apply throughout each session.

## The four policies

The stop applies to the confirmed remaining quantity after a committed TP1. A qualifying PE has traded at least one point below its entry on an admitted tick before TP1. The qualification includes exactly one point. The table shows the resulting stop for an entry at ₹200.

| Policy | First trade with qualifying dip | Later trade with qualifying dip | Any trade with smaller dip |
|---|---:|---:|---:|
| R0 | ₹200 | ₹200 | ₹200 |
| conditional | ₹199 | ₹199 | ₹200 |
| first_r0 | ₹200 | ₹199 | ₹200 |
| conditional_075 | ₹199.25 | ₹199.25 | ₹200 |

The first trade is the first position opened on the trading date. It counts even if the position closes before reaching TP1. A rejected entry does not count. The 0.75 trial changes only the allowance. It keeps the one-point dip threshold and includes first trades. The two changes are tested separately. The policies leave entry permission and the original stop unchanged.

## Results and recovery

The default run folder is `Desktop\BotResults\GateB35A\<timestamp>`. Each case has its own Workbooks, Sessions and Analysis directories. Share **GateB35A_analysis.zip** at the top of the dated folder. The runner publishes the ZIP after completing the sessions.

If interrupted, wait for the old process to stop, then run the following from AppleMango.

```powershell
python -B -m myQuant.tools.gate_b35a --resume-latest
```

This selects the latest unfinished batch and checks the saved plan, input files, rule fingerprints, session config and workbook hashes. A session without a completed record reruns from its beginning. To select a specific unfinished folder use `--resume <folder>`. Use the original code and arguments when resuming. Repeat any custom `--archive`, `--input-dir` or `--output` options. A new run without resume creates a new folder.

The optional `--input-dir <folder>` reads a folder of tick CSVs with the current rules, bypassing the archive rule comparison. Keep only supported NIFTY recordings there. Ambiguous names fail validation. A file identified as PE must agree with any recorded symbol.

## Reading the evidence

- `first_trade_summary.csv` separates first and later trades within each case. It counts complete positions including those that missed TP1, positions reaching TP2, slow TP2s, losing positions and net after charges.
- `bot_summary.csv` and `sessions.csv` provide whole-bot and session results. Compare first and later totals, negative P&L, worst day, trade counts and which later entries changed.
- In `tp1_ratchet.csv` and `tp1_outcomes.csv`, `first_trade` comes from the entry sizing ledger. `qualifies_r1` records the original dip test even when the policy overrides it. `actual_allowance_points` is the committed distance. A fully closed position has no remaining stop.
- The other tables follow [the B3.3 evidence format](GATE_B33.md). A slow TP2 takes more than ten seconds after TP1. Match positions across cases by source hash, entry tick and entry price. Recording numbers are PE-only and differ from B3.3. Position IDs are local to a replay.

These settings live under `GATE_B35A` in config/defaults.py. The study uses the existing frozen FILE_PAPER replay machinery. Neither the GUI defaults nor the production execution path select these experiments.

## Comparing points

Open `points_comparison.csv` at the top of the ZIP. Each policy has all, first and later rows. Deltas are policy minus reference, using R0 and conditional as references. The all row includes changed entries and is the sum of first and later results for totals. Means are per closed position. Negative totals add only losing positions under the stated points measure.

- **Fixed split points** compare price movement before fees at a constant 50/50 weight between TP1 and the final exit. A single exit uses its full move. Use this column when lot rounding would otherwise change the comparison. It is a price comparison, not a fill simulation.
- **Gross points** follow the workbook. Add the gross P&L of the position’s exits and divide by its original quantity. A position contributes once, regardless of size. The actual proportions sold matter.
- **Net points** use the same calculation after recorded charges. Fee points are gross minus net. Fixed fees per unit depend on size, so use the fixed split column to compare the underlying price moves.
- Example with a ₹200 entry, TP1 at ₹202 and the remainder sold at ₹205. A 50/50 exit contributes +3.50 gross points. Selling seven lots and then eight contributes +3.60 gross points. The fixed split result is +3.50 for both.

Each case includes `position_points.csv` with the actual final move and the three point measures. Sessions, bot summary and first-trade summary also carry points. The ZIP’s `points_change_by_entry.csv` matches the recording, entry tick and price. Filter by a single policy and reference before summing. Added entries contribute their points and removed entries subtract theirs. The final exit move delta is available only for a matched entry.

All point reports are generated from the saved sessions after replay. An interrupted run can resume unchanged. To rebuild an existing completed run, use `python -B -m myQuant.tools.gate_b35a --resume "<dated run directory>"` with the original inputs. The runner verifies completed sessions and regenerates the report.
