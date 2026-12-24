# Gate F2.2 — extended APPLE recovery

From the AppleMango root run the following command in PowerShell.

```powershell
python -B -m myQuant.tools.gate_f22
```

One process runs one FILE_PAPER recording at a time. The program checks the original Gate F1 run in `Desktop\BotResults\GateF1\20261218_115231_249147` and the original 176 tick CSVs before creating a dated folder in `Desktop\BotResults\GateF22`. Leave the original folders in place. The F2.1 review files are not required.

## Pause and resume

Press Ctrl+C once during playback and wait for the pause confirmation. A completed recording is saved after its workbook, order evidence, sizing and settled legs have been checked. A sudden shutdown may require rerunning the interrupted recording. After the first process has stopped, run

```powershell
python -B -m myQuant.tools.gate_f22 --resume-latest
```

Use `--check` for a read-only preflight or `--resume-latest --check` to verify saved progress. Use `--resume "full path to dated folder"` for a specific run. Resume never launches a fresh batch. A change in code, settings, rules, recording hashes, reference data or saved evidence stops the run. An unfinished ZIP can be regenerated from the completed checkpoints.

## Study design

* **F1_Z0** reuses zero-reserve F1. Ordinary paper capital is INR 300,000, with a 5% daily allowance, 10% per-trade budget, two-lot first trade cap, one extra sizing point and the original 12-point stop. All exit settings and existing APPLE protections are retained.
* **F2A** blocks an otherwise permitted non-first APPLE entry only if the 30-second rise is at least five entry ATRs, recovery efficiency over 180 seconds is below 12.5%, and none of the five earlier observations reached five ATRs.
* **F2B** uses the same veto and sets the Zone C ceiling to 75% of ordinary lots when the same extension and low efficiency conditions hold and at least three earlier readings reached five ATRs. Whole lots round down. The original opening allowance, remaining daily capacity, per-trade limit and cash still constrain the BUY. One or two hits, higher efficiency and incomplete evidence retain the F1 treatment. No special reserve is used.

Each observation uses the last accepted quote at or before 12, 11, 10, 9 or 8 seconds before entry. Re-anchor the 30-second comparison to that quote and divide by the ATR then available. Ties at entry end at the decision tick. The file-only research adapter uses the existing market window. The F1 screen reconstructs these readings from the original tick prefix and uses the logged APPLE efficiency. No trade outcome determines eligibility.

A recording is independent of all others. F2A diverges from F1 only at the first veto. F2B diverges from F2A only when an eligible persistent recovery appears. The runner checks the actual F2A path, including replacement opportunities, before choosing reuse. Each required replay starts at tick one. Both policies use ordinary engine sizing and settlement. No GUI profile, live path or default rule is changed.

## Share the results

Share `GateF22_analysis.zip` in the completed run folder. The archive contains the plan and CSV evidence. Workbooks and resumable session JSONs stay local.

* `comparison/overall.csv` and `comparison/comparison.csv` compare the reference, F2A and F2B in points and INR. F2B versus F2A isolates the change in sizing and its subsequent effects. Combined summaries add independent paper recordings.
* `comparison/matched_positions.csv` pairs by recording, tick, rule and price. `replacement_entries.csv` separates missing and added opportunities from resizes. An added entry need not correspond one-for-one with a removed entry.
* `comparison/paired_sessions.csv` reports changes in settled drawdown. This excludes unrealized exposure. `cohorts.csv` describes actual positions, so vetoed entries appear in the reference and decision logs.
* Each policy's `Analysis/apple_decisions.csv` records non-first APPLE opportunities that reached the research decision, measurements, intervention, execution and next entry following a veto. Multiple vetoes may precede the same later BUY. `origin` identifies the actual recording result used. A reused result retains its original workbook and config hash.

## Developer verification

```powershell
python -B -m unittest myQuant.tests.test_gate_f22.TestGateF22
$env:GATE_F22_ARCHIVE_CHECK = '1'
python -B -m unittest myQuant.tests.test_gate_f22.TestArchivedGateF22
Remove-Item Env:\GATE_F22_ARCHIVE_CHECK
```

The optional check exercises recordings 001, 016 and 150 using a temporary output folder. It verifies reuse, a 75% allocation, vetoes, replacement entries, a pause and resume, checkpoint tampering and the analysis archive.
