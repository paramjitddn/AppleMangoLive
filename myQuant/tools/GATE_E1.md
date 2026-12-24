# Gate E1 paired APPLE calibration

Run in Windows PowerShell from AppleMango. The GUI can stay closed.

```powershell
Set-Location -LiteralPath "C:\Users\user\projects\AppleMango"
python -B -m myQuant.tools.gate_e1 --check
python -B -m myQuant.tools.gate_e1
```

A plain launch creates a new dated folder in `Desktop\BotResults\GateE1`.
The script verifies the 176 CSVs under `Inputs_176` against the study catalogue.
It runs every file twice, first E1_BASELINE (warnings), then E1_PROTECTION
(1D and 2C vetoes). Each session starts fresh. The runner uses the regular
FILE_PAPER permission path, dummy capital of INR 300,000, 10% per trade,
5% daily, first trade two lots, 12-point BSL, R0 ratchet, TP1/TP2 at 2/5,
75/75 CTS, trailing on and a 15:10 cutoff. It reads defaults directly and
does not import saved GUI preferences. No special one-point sizing reserve,
selective replay or reuse of earlier studies. Only the artificial playback
sleep is removed. Ticks retain their recorded times.

## Pause and resume

Press Ctrl+C once. Allow the current session to finish and wait for the prompt.
After a power loss, any unfinished session starts again. Never run two processes
against the same dated folder. Use the same checkout, settings and CSVs.

```powershell
python -B -m myQuant.tools.gate_e1 --resume-latest --check
python -B -m myQuant.tools.gate_e1 --resume-latest
```

The check is optional. The shortcut selects the latest unfinished dated run
and never creates one. Use `--resume "full path to dated folder"` for a specific
run. If only packaging was interrupted, resuming verifies the results then
rebuilds the final ZIP. Input, code, rules or settings changes prevent mixing
batches. Restore changed files or start a fresh batch. Keep the workbooks and
JSON checkpoints in place. A workbook alone is not a completion marker.

## Results

Share `GateE1_analysis.zip` from the dated folder. It contains the plan,
summary, comparison, paired session results, and separate tables of entries,
decisions, settled exits, TP1 and position-level points per case. Retain the
individual Excel files under each case's `Workbooks` for full tick and rule
diagnostics. The ZIP excludes large workbooks. Gross and net points use all
sold units and count each position once. Slow TP2 means more than 10 seconds
after TP1. Material loss means no TP1 and at least one gross point lost.
Replacements are distinguished by recording and entry tick.
