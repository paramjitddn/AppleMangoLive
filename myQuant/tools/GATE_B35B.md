# Gate B3.5B | Pre-TP1 evidence

This tool reads settled FILE_PAPER records and the original tick CSVs. It never starts the trader or changes any entry, stop, target, order, lot size or frozen config. Keeping labels and entry observations in separate files helps avoid using future information in EntryRules or AvoidRules.

## Run in PowerShell

```powershell
Set-Location -LiteralPath 'C:\Users\user\projects\AppleMango'
python -B -m myQuant.tools.gate_b35b --side PE
python -B -m myQuant.tools.gate_b35b --side CE
```

The default is PE. It selects the latest completed Gate B3.5A archive and the first_r0 case. CE independently uses the latest Gate B3.3 conditional case. One case per side keeps the same entries from being counted repeatedly across policies. Use `--archive "<full path to analysis zip>"` to pin the recording set, `--policy R0` to review a different available case, or `--output "<directory>"` to override the destination. Keep the Workbooks directories beside each source ZIP and retain the original CSVs where plan.json points. The two accepted timestamp formats are ISO with an explicit offset and epoch milliseconds.

Results go to BotResults/GateB35B. Each ZIP name includes the side, policy and source run. Repeating the same analysis replaces that derived ZIP after a successful build. The input archive is read-only. Rerun this report after an interrupted build. No engine replay is needed.

## What the report measures

- **entry.csv** includes the decision-time fields recovered from ENTRY_ANALYSIS by decision ID, with executed position, quantity, time and price checked. It includes momentum quality, green ticks, ATR, EMA gap and slopes, recent and session high context, drift, rebound and time since the preceding entry. Fields beginning with prior_ use the tick before the BUY as their endpoint. The 5, 15, 30 and 60 second windows use the last tick at or before the lookback boundary. A boundary over two seconds old is unavailable. The 1, 3 and 10 tick changes include the BUY tick. Entry features never include later ticks sharing that timestamp.
- **checkpoints.csv** measures unresolved trades at 5, 10, 15, 20, 30, 45 and 60 seconds. Only prices at or before the clock checkpoint are visible. A TP1 sale or exit on the boundary removes the trade from that comparison. No new tick or a latest price older than two seconds gives usable=False. This diagnostic does not alter feed health. Inspect max_gap_s for interruptions within an otherwise usable window. The cumulative measures cover entry through the latest available tick. Last-five-second movement has a separate lookback. A checkpoint is evidence for position management only.
- **outcomes.csv** supplies the eventual labels. A settled Take Profit 1 leg is a hit. A closed trade without TP1 is a miss unless only the session end or replay finalizer closed it, in which case it is censored and excluded from the comparisons. A later forced exit does not invalidate an earlier TP1. Slow TP2 uses the archive's threshold measured from TP1. Fixed points average the two price moves for split exits. Gross and net points use original quantity and actual fills. Use recording and position_id within a side and policy to join the files.
- **cohorts.csv** counts eligible observations, unavailable snapshots, hits, misses, slow TP2 and points. Zero seconds means the entry decision. At each later time the hits represent positions that reach TP1 after that checkpoint. First means the first accepted position of the date, even if it misses TP1. Net points here are the actual full-position results, including any trading after TP1.
- **entry_rules.csv** gives the same entry statistics by rule. **sessions.csv** and **study.json** retain source, rule, workbook and code fingerprints plus the thresholds used.

## Metric definitions

All moves are in option premium points unless labelled otherwise. Path is the sum of absolute tick changes, including down moves. Mean absolute tick divides path by the number of transitions, including unchanged ticks. Signed efficiency divides net movement by path. Range position runs from zero at the low to one at the high. Uptick share excludes unchanged ticks. Prior acceleration compares the last five seconds of speed against the preceding ten. Volume per second uses cumulative increments only. A zero-only, falling, missing or invalid series is unavailable. Blank values represent missing or undefined quantities, never automatic zeros.

MFE is the largest favorable move since entry and MAE is the magnitude of the worst adverse move. Bounce is distance above the low. Giveback is distance below the high. Seconds since the high or low start from the first occurrence of that extreme. Below-entry share uses elapsed time with the last known price, and crossings count transitions between below and at-or-above entry. Rebound speed is measured from the low to the latest tick. ATR scaling uses entry ATR throughout. Activity versus prior 60 seconds compares current mean absolute tick movement with its pre-entry equivalent.

## Read separation.csv

Start with group=all or later and seconds=0. Use supported=True. Each metric has TP1 hit and miss medians plus coverage. The earliest two thirds of distinct recording dates choose a direction and a weak quartile boundary. The remaining dates test that same direction and boundary. This is a retrospective stability check on previously studied recordings. Future validation requires fresh sessions. No rule threshold is selected for the bot.

AUC measures the probability of ranking a random hit over a miss using the earlier direction. Ties receive half credit. Values near 0.5 show little ranking power, and values below 0.5 on later dates indicate reversal. Weaker AUC is the smaller of the two estimates. A supported comparison needs at least five usable hits and five usable misses across at least three distinct dates per outcome, with 80% coverage per outcome in each period. These are exploratory reporting conventions. Small samples and many related metrics limit precision.

Within-recording, within-rule and within-premium-band AUC average equally across groups containing both labels on all dates. Premium bands are 50 points wide. These checks look for differences caused by the mix of contracts, rules or market conditions. Group counts are provided. These checks are descriptive and do not replace the later-date comparison.

Compare late_flagged_misses with late_flagged_hits and late_flagged_slow_tp2. Ties at the cutoff can flag more than a quarter. The flagged net points sum actual historical positions. They do not simulate rejecting an entry or closing earlier. A miss can still earn money and a TP1 hit can still lose after charges. A high AUC alone does not justify a change to a trading rule.
