# Gate C1.3 | Astra sizing reserve

Run these commands from PowerShell in AppleMango. The check reads the Astra
workbooks and original ticks and validates the study without starting a batch.

```powershell
Set-Location -LiteralPath "C:\Users\user\projects\AppleMango"
python -B -m myQuant.tools.gate_c13 --check
python -B -m myQuant.tools.gate_c13
```

After an interruption, once the previous process has stopped, run the following
from the same directory. This checks the saved plan and completed workbooks
and starts with the first unfinished recording and case.

```powershell
python -B -m myQuant.tools.gate_c13 --resume-latest
```

Use `--resume <dated-folder>` to choose a specific run. Do not launch two
writers against the same run. Repeat any custom options. Each completed
recording and case is saved separately. An interruption mid-session causes
that one session to be replayed. A failed evidence check stops the batch.

## Experiment

The full batch checks 149 source hashes against Astra, including the 15
December recordings. Each of 78 CE and 71 PE sources gets three independent
FILE_PAPER sessions, for 447 replays. No shared capital or position state.
The reference compares entry/exit times at dashboard resolution, prices,
quantities and exit reasons with Astra. IDs are generated anew.

| Case suffix | Sizing distance including reserve | Initial stop trigger | Stop after TP1 |
| --- | ---: | ---: | --- |
| reserve_000 | 12.00 | Entry −12 | Entry |
| reserve_050 | 12.50 | Entry −12 | Entry |
| reserve_100 | 13.00 | Entry −12 | Entry |

GATE_C13 in defaults.py inherits the Gate B capital and fixed-stop settings.
Each session uses ₹300,000, 10% per trade, 5% per day and a two-lot first
entry. The reserve changes the fee-inclusive trade and daily sizing ceilings
only. The normal cash ceiling, entry rules, stop trigger, ratchet, TP, CTS,
trailing and fill logic stay in place. Later entries use their own session's
realized results. No reserve is charged to realized P&L. There is no simulated
stop slippage or guarantee of execution in this study.

## Results

Share `Desktop\BotResults\GateC13\<timestamp>\GateC13_analysis.zip`.
It appears only after the full selected batch reconciles. Each case keeps
its workbooks, session JSON and CSV analysis beside the ZIP. The root can
also follow MYQUANT_DATA_DIR. The ZIP includes the plan with local source
paths and omits the large workbooks and tick files.

- `summary.csv` separates calls and puts and reports all, first and later
  positions. The first and later rows already contribute to the all row.
- `comparison.csv` gives each reserve minus the reference, separately by
  side. Matching uses the recording and entry tick, so later entries at
  different ticks count as added or missing. Slow means TP2 more than
  10 seconds after TP1. Same-time hits count as fast.
- Each case includes sessions, entry sizing, TP1 ratchets, exit legs and
  position points. Gross and net points use the actual total P&L divided by
  original quantity for each position. Loss totals are signed.
- The Entry Sizing sheet keeps estimated_bsl_loss at the actual trigger.
  sizing_loss and daily_headroom / trade_headroom use the case reserve.
  over_daily_at_13 and over_trade_at_13 in the CSVs are common hypothetical
  exposure tests using a 13-point exit including fees. Neither indicates
  an actual breach. above_either_13 counts each position once.

For a small development run, `--input-dir` selects a flat folder of original,
hash-verified Astra CSVs. Use a separate `--output` folder for these subsets.
`--archive` can select a relocated Astra workbook folder. For the full
experiment omit these flags. A partial input set never passes full preflight.
