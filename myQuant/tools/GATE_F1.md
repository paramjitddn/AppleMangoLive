# Gate F1 — protected APPLE sizing study

In PowerShell, from the AppleMango project root, run

```powershell
python -B -m myQuant.tools.gate_f1
```

The console prints the dated run folder under `Desktop\BotResults\GateF1`. There are 352 new file-paper sessions. Start and resume use one Python process by default. Each recording runs first with zero reserve and then with INR 100,000. Parallel execution is optional with `--workers 2`. The script never enables a broker or changes saved GUI settings.

## Pausing and resuming

Press Ctrl+C once. Leave the window open until the active sessions finish and the console confirms the pause. After the previous process has stopped, use

```powershell
python -B -m myQuant.tools.gate_f1 --resume-latest
```

Each verified session has its own workbook and an atomically saved JSON checkpoint. A shutdown during a recording may require replaying that recording. An unfinished ZIP can be regenerated without replaying completed sessions. Avoid launching two copies on the same run folder.

* `--check` validates the baseline without creating a run.
* `--resume-latest --check` counts verified checkpoints without starting the engine.
* `--resume "full path to dated folder"` selects an exact run.
* `--resume-latest` never launches a fresh study. A change to the recorded engine, rules, sources, configuration, baseline or evidence stops resume. Keep the original files in place until the run finishes.

## What stays fixed

The baseline reads all 176 E1_PROTECTION records and validates the original plan, recording hashes, settings, rules, workbook hashes, decision IDs, daily allowance, charges and settled quantities. E1 predated zone sizing. Its historical configuration fingerprint excludes only that new section. The optional verified E2.3 reference provides historical cohort labels for the 29 high-quality APPLE entries and other groups. It has no role in trading decisions. E1 rows are marked UNZONED when that label file is absent.

Both new cases enable the file-only 1D and 2C vetoes, ordinary capital of INR 300,000, a 5% opening daily allowance, 10% maximum trade risk, a two-lot first-position cap, Zone C at 50% and one extra point for sizing. The actual 12-point BSL and remaining exit policy stay unchanged. Each recording starts independently.

* F1_Z0 has no special reserve.
* F1_Z100 has INR 100,000 extra premium funding for Zone A only. It cannot increase either risk limit.
* Compare F1_Z100 with F1_Z0 to isolate the reserve. E1 to F1_Z0 includes both the one-point buffer and zone allocation.

Both cases replay every recording from the first tick. Available funds enter the preliminary lot calculation before zone classification. Identical historical Zone A activity cannot prove identical permission, sizing and later risk state. Each session saves a checkpoint before the next one begins in sequential mode.

## Reading GateF1_analysis.zip

Start with `comparison/overall.csv`, `comparison/comparison.csv` and `comparison/reserve_utilization.csv`. Then use the zone, rule and allocation tables for attribution. `comparison/validation.csv` identifies the workbook and minimum estimated risk headroom for each recording. Positive `losses_saved` means the sum of losing trades became less negative. Full decision, sizing, sale and ratchet rows are available separately for each policy. Workbooks stay local.

* Position identity uses recording number, engine tick, rule and price. Multiple ticks can share the same timestamp. The replacement file lists missing and added trades separately. These rows are potential replacements with no assumed causal pairing.
* The 29-trade retention count tracks the same entry opportunity. The before and after zone columns show any subsequent reclassification.
* Drawdown is measured at settled sale legs within a recording. It excludes unrealized excursions. Aggregate P&L sums independent paper sessions. Return per lakh of premium turnover uses cumulative purchases. Neither represents a compounded account return.
* Reserve used estimates premium plus buffered round-trip charges above ordinary funding. Utilization percentiles include only trades using reserve. The sizing estimate cannot guarantee an exit price.

## Developer checks

```powershell
python -B -m unittest myQuant.tests.test_gate_f1.TestGateF1
$env:GATE_F1_GUI_CHECK = '1'
python -B -m unittest myQuant.tests.test_gate_f1.TestArchivedSerialParity
Remove-Item Env:\GATE_F1_GUI_CHECK
```

The opt-in test compares both settings on recordings 016 and 028 against the GUI serial backend under the same frozen configuration. It compares permission evidence, sizing, TP1 adjustments and each settled sale, ignoring run-specific identifiers. It does not automate the graphical windows.
