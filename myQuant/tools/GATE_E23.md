# Gate E2.3 — APPLE entry experiment

Run from AppleMango in PowerShell with the GUI closed or idle.

```powershell
Set-Location -LiteralPath "C:\Users\user\projects\AppleMango"
python -B -m myQuant.tools.gate_e23
```

A plain start creates a dated folder under `Desktop\BotResults\GateE23`.
Keep the Gate E1 folder `20261217_190152_533793`, its protected session
checkpoints and workbooks, and `GateE1\Inputs_176` in place throughout.
The runner checks the original plan, source hashes, code, rules, frozen
configuration and signed evidence. It reads the protected E1 results in place.
An optional `--check` verifies the inputs and counts required replays
without creating a run. It scans the protected evidence and can take several minutes.

## Pause and resume

Press Ctrl+C once, let the current session finish, and wait for the prompt.
If power is lost, any session without a completed JSON checkpoint is replayed.
Never launch two processes against the same folder.

```powershell
python -B -m myQuant.tools.gate_e23 --resume-latest
```

This selects the newest incomplete dated folder. It exits if none exists.
For inspection only, append `--check`. To choose a specific batch use
`--resume "absolute path to dated folder"`. Repeat any custom `--output`
when using the shortcut. Changed evidence or settings stop a mixed resume.
If packaging was interrupted, resume verifies the checkpoints and rebuilds the ZIP.

## Fixed experiment

The only policy differences are additional vetoes on otherwise permitted
APPLE entries. All four use protected E1 FILE_PAPER (1D and 2C on), dummy
INR 300,000, 10% per trade, 5% daily, the existing two-lot first-trade cap,
12-point BSL, R0, TP1/TP2 at 2/5, 75/75 CTS, trailing on and 15:10 cutoff.
All sizing and exit logic stays in the existing engine.

- E23_REFERENCE uses protected E1.
- E23_A requires at least five prior APPLE blocks from at least two distinct
  existing reasons within the previous 75 seconds and a positive 10-second
  price change.
- E23_B requires a 30-second rise of at least five current ATRs and momentum
  quality of 60 or higher.
- E23_COMBINED blocks either match. A takes precedence if both match.
  Both match flags are recorded.

Both candidates require valid 180-second recovery efficiency below 12.5%
and fewer than two executed APPLE BUYs in the recording. Count actual fills,
including replacements. Any executed BUY clears earlier blocks. Warnings
and experimental vetoes do not feed back into A. Missing inputs do not
trigger the corresponding candidate. No cooldown or sizing multiplier is added.

Favorable is an observation after any prior BUY, with zero recent APPLE blocks
and a signed 30-second move from zero inclusive to five ATR exclusive.
High quality additionally requires recovery efficiency of at least 16%.
Both flags are diagnostic only.

## Optimization and interpretation

For each recording, the first change in an experimental policy must be a
veto of a permitted reference entry. A policy without such a match shares
the verified reference result. A policy with a match gets an independent
replay from the first tick through session end, including other entry rules,
retries and risk changes. The first actual veto must reproduce its reference
tick and reason. The script never removes trades from a completed result
to estimate performance. Raw workbook case IDs and hashes identify the
originating run. Use policy and origin to identify each comparison.

Share `GateE23_analysis.zip`. The summary and comparison tables report
losses, points, charges, strong trades and slow TP2 preservation across
all trades and APPLE, split by side. The position table tracks high quality.
Trade changes match recording plus entry tick to distinguish replacements.
In apple_decisions each veto includes the next actual entry of any rule
when one exists. Several vetoes can precede one BUY, so do not sum those
next-entry outcomes. Workbooks for fresh replays remain under each policy.
This is a historical calibration study on the same sample used for discovery.
