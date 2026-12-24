# Gate B3.3 paper replay

From PowerShell in AppleMango, use the default RA8 archive with its original tick files and rule hashes.

```powershell
Set-Location -LiteralPath 'C:\Users\user\projects\AppleMango'
python -B -m myQuant.tools.gate_b33 --check
python -B -m myQuant.tools.gate_b33
```

The December 13 archive has 70 CE and 64 PE recordings. Three complete FILE_PAPER sessions per recording give 402 replays. Each starts flat with ₹300,000 of dummy capital, a 10% trade cap and 5% daily limit. Each session runs the existing entry permissions, exits, trade history and fees. There is no shared slot between CE and PE.

Use the following command only after an interrupted process has stopped.

```powershell
python -B -m myQuant.tools.gate_b33 --resume-latest
```

A completed session has a saved JSON record and matching workbook. The runner verifies them before skipping that session. Interruption during a session restarts that recording and policy from the beginning. A partial ZIP can be rebuilt. Keep the same settings and code while resuming. To select an unfinished dated directory use `--resume <folder>`. Repeat any custom input and output options. The default result is `Desktop\BotResults\GateB33\<timestamp>\GateB33_analysis.zip`. Share that ZIP. The full workbooks remain next to it in the case directories.

For fresh recordings use `--input-dir <folder>` in place of the RA8 archive. That option uses the current rule files without comparing them against the RA8 rule hashes. Keep only tick CSVs in the directory. Supported names are NIFTY CE or PE livePrice files and historical numeric date names ending in C or P. Unknown filenames fail preflight. `--output <folder>` changes the batch destination.

## Protection after the confirmed first sale

| Policy | CE | PE |
|---|---|---|
| R0 | Entry | Entry |
| R1 | Entry minus 1 | Entry minus 1 |
| conditional | R1 when entry to TP1 takes strictly over 15 seconds, otherwise R0 | R1 when the lowest trusted price since entry has been at least 1 point below entry, otherwise R0 |

The threshold values are in GATE_B33 in config/defaults.py and enter the frozen FILE_PAPER config before the run. The conditional case uses the R1 risk reduction as its maximum allowance and selects the actual stop on each settled TP1. Its TP1 Ratchet sheet records the choice. A one-lot sale that closes the position leaves no stop. The ordinary GUI, streaming and broker paths do not use this study.

## Reading the ZIP

Each case has separate CSVs. Use side and recording to separate the two bots. Within a case join by recording and position_id. Across cases match the source and entry tick, checking price. Position IDs are local to each replay. The one-based tick numbers disambiguate rows with identical exchange timestamps.

- **bot_summary.csv** has side-level outcomes for the entire replay, including trades that never made TP1. Negative totals sum whole losing positions.
- **tp1_groups.csv** compares counts and medians by side and outcome. A gap flag counts positions with tick gaps above five seconds during the trade. Flagged rows remain available.
- **tp1_outcomes.csv** gives one row per settled TP1. Entry and TP1 momentum, ATR and EMAs are snapshots of the existing strategy. Price movement, overshoot, pre-TP1 dip, efficiency and actual lookback durations use only the tape through TP1. Efficiency divides entry-to-TP1 gain by total absolute price movement over the interval. Raw price features can differ from indicator history if the engine excludes ticks.
- **tp1_paths.csv** contains the price sequence from a short lead-in through the final sale. Times are relative to TP1, points relative to entry. Several event flags can share a tick.
- **sessions.csv**, **entry_sizing.csv**, **tp1_ratchet.csv** and **exit_legs.csv** retain the B3.2 audit detail. The ZIP also contains the run plan.

| Outcome | Definition |
|---|---|
| same_tick | TP1 and TP2 executed on the very same tick |
| fast_tp2 | TP2 on a subsequent tick within 10 seconds of TP1, including a later tick stamped with the same time |
| slow_tp2 | TP2 more than 10 seconds after TP1 |
| no_tp2 | A different exit closed the remainder. Inspect final_reason to split BSL and CTS2 exits |
| cut_short | Session end or recording finalization interrupted observation |
| flat_at_tp1 | No remaining quantity after TP1 |

The 10-second boundary affects reporting only. Use tp2_seconds and ticks_after_tp1 to regroup the data. For a decision taken at TP1 exclude same-tick exits and flat-at-TP1 positions, keep cut-short cases separate and check sensitivity to gaps. Outcome, final exit fields and post-sale checkpoints are future evidence. A checkpoint is blank when the position was no longer open on the first tick at or after that offset. Compare conditional results to R0 and R1 across whole sessions since altered exits affect later opportunities.
