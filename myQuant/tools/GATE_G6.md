# Gate G6 — native F38-B equivalence

Use Windows PowerShell in the AppleMango project. All 180 recordings run
sequentially from tick one in a single Python process. This command uses
FILE_PAPER with dummy capital, the native frozen F38-B policy, and only the
file reader and paper executor. The GUI preview lock remains in place.
No broker connection, external order, research strategy installer, parallel
worker pool or per-session Excel export is used.

## Check, run and resume

```powershell
Set-Location -LiteralPath "C:\Users\user\projects\AppleMango"
python -B -m myQuant.tools.gate_g6 --check
python -B -m myQuant.tools.gate_g6
```

Allow roughly three hours based on the initial sample. Performance depends
on the recording and laptop load. Keep the laptop plugged in and awake.
Use only one invocation for a given run. Each fresh launch creates a dated
folder in `Desktop\BotResults\GateG6`.

- Press Ctrl+C **once** to save the current recording and pause. Wait for
  the pause message. A second interrupt or sudden shutdown can leave the
  current recording unfinished. Resume replays it from the beginning.
- To stop automatically after a number of new recordings, append
  `--max-sessions 10` to the launch or resume command.
- To resume the most recent unfinished run, use the following command.

```powershell
python -B -m myQuant.tools.gate_g6 --resume-latest
```

Use `--resume-latest --check` for a read-only check of the saved run.
Use `--resume "full path to the dated folder"` to select a particular run.
Repeat a custom `--output` when using `--resume-latest`. If no unfinished
run exists, `--resume-latest` exits without starting one.

## Evidence and results

Keep the original recordings, rules, settings, code and archived research
folders in place. G6 checks the original F38C ZIP, the 180 input hashes and
the corresponding signed session records, including earlier shared F1 and
F34 through F38 records. These provide the original permission decisions and
ratchet data. A changed plan or damaged checkpoint stops the run. Restore
the original file or start a fresh run. The final ZIP appears only after
all recordings have completed. A temporary file is never a checkpoint.

Share **GateG6_analysis.zip** from the dated run folder. It contains the
plan, summary, session results, decisions, positions, TP1 ratchets, exit
legs and field-level differences. The plan includes local recording paths.
A completed comparison with differences produces a ZIP and exits with code
1. An incomplete replay or missing evidence stops without claiming a match.

G6 compares decisions which selected a rule or granted permission, matching
the archive's scope. It uses engine tick numbers, entry ownership and ordered
exit legs. Random run IDs and playback time are excluded. Numeric tolerance
is 0.000001. Gross strategy points give equal weight to the legs of each
trade. Net points use profit after costs divided by original quantity.

The reference has 5,371,916 ticks, 44,167 decisions, 1,003 positions, 811
TP1 adjustments and 1,814 exit legs. Expected results include 2,257.375 gross
strategy points, 1,660.469 net points and INR 1,777,255.55 net profit.
Equivalence requires matching individual events as well as totals.
