# APPLE gates A and B

## Gate E1 in the Paper Test tab

**Enforce APPLE 1D + 2C vetoes (file simulations only)** starts unchecked.
Leave it off for the warning-only baseline. Check it for the candidate.
Use the same recordings and settings, distinct results filenames, and inspect
the APPLE line in the review dialog before starting each run. The frozen switch
applies to the entire single or serial FILE_PAPER run. A subsequent toggle
affects only the next launch. Streams always retain their original behaviour.

The two CSV rows stay WARN_ONLY. Both must be enabled for the candidate.
Only otherwise permitted initial APPLE entries reach the additional decision.
The permission engine uses the shared measurements below, records APPLE_1D
or APPLE_2C as the block reason, and evaluates the next opportunity afresh.
Missing history leaves the existing permission intact. The diagnostic worker
uses the original decision metrics. No special sizing reserve, extra cooldown,
exit change or broker access is introduced. Compare like-for-like GUI settings.
The older four-case research runner includes a separate one-point sizing reserve.

## Dedicated offline study

Run the following in Windows PowerShell.

```powershell
Set-Location -LiteralPath "C:\Users\user\projects\AppleMango"
python -B -m myQuant.tools.gate_apple
```

The normal run includes verification. To see the replay workload first, use
`python -B -m myQuant.tools.gate_apple --check`. This optional check reads the
archive without saving a run or starting the engine. It reports the minimum
number of replays plus any additional variants required after fresh R0 sessions.

To pause, press Ctrl+C once and wait for the process to exit. After a shutdown or
interruption, open PowerShell in AppleMango and run

```powershell
python -B -m myQuant.tools.gate_apple --resume-latest
```

Use `--resume-latest --check` to verify the completed work without resuming.
Use `--resume "path to dated run"` to choose a folder explicitly. If you changed
`--output`, repeat it with the shortcut. Only one process should use a run folder.
The shortcut skips finished batches and never starts a new one. Input, rule, code,
config or evidence changes stop the resume. Keep the original files in place.
A session counts only when the workbook and the checkpoint have passed validation.
An unfinished replay starts again at the beginning of that recording and policy.
The final ZIP is published after all sessions and comparisons have completed.

## Gate C1 and C2 in regular paper sessions

The two switches in `config/empirical_entry_rules/AvoidRules.csv` are
`AVOID_APPLE_INEFFICIENT_RECOVERY` (1D) and
`AVOID_APPLE_PERSISTENT_WEAKNESS` (2C). Set either row's `enabled` to
`FALSE` before starting a session to silence it. Restore `TRUE` to observe it
again. Keep `action=WARN_ONLY` and `unresolved_policy=IGNORE`. The thresholds
come from the run's frozen `empirical_entry_permission.apple_observation`.
Both switches off also skips the extra quote snapshot.

With protection off, after the initial permitted APPLE order workflow returns, the engine retains
a snapshot through that decision tick for the existing diagnostic writer.
It excludes prior vetoes, working BUY rechecks and later fill ticks. The writer
adds `pre_entry_activity_10s` (points per move), `recovery_efficiency_180s`
(fraction) and `preceding_weakness_votes` (0 to 3) to the permission record's
`apple_preentry` and the filled entry's `analysis_telemetry`. Missing values
stay null. Match `ENTRY_SHADOW.matched_shadow_rule_ids` with `ENTRY_ANALYSIS`
using `entry_decision_id`. Check the diagnostics summary for queue drops before
treating an absent warning as a negative result. The writer has no control
over permission, quantity, cancellation or risk.

Gate B still runs its experimental vetoes separately. Its preflight requires
the reviewed default CSV with both warnings enabled. It verifies historical
results against the original CSV and configuration hashes. Sessions recorded
before Gate C have no new warning fields. Start a new comparison after a code
or configuration change. Never resume across those versions.

## Gate A, frozen definitions

`GATE_APPLE` in `config/defaults.py` supplies the study settings. The runner
freezes them with the C1.3 sizing policy for each recording. Both tests run only
on already permitted `ENTRY_APPLE_EMA000_0025_RH00_02` decisions. Existing
vetoes retain precedence. Missing required inputs leave the original decision in
place. Each later opportunity is evaluated afresh, with no cooldown or price floor.

* **1D** requires at least five green ticks, signed EMA gap in [0, 0.0125),
  positive signed 30-second drift and positive momentum delta over the last three.
  Mean absolute price movement must be strictly below 0.20 points per move from
  the last quote at or before T−10s through the penultimate quote. At least one
  move is required, and the anchor may be at most two seconds early.
  Starting at the last visit to the lowest price in the inclusive 180-second
  window, divide the rise through the decision tick by the total absolute price
  movement over that path. The result must be strictly below 7.5%. Require
  complete history, nonzero movement and no gap over five seconds, including
  across the left boundary.
* **2C** requires fewer than five green ticks and nonpositive momentum delta over
  the last three. For each offset −1, 0 and +1 second, require both
  `P(30+offset) > P(15+offset) > P(5+offset)` and `previous < P(10+offset)`.
  At least two offsets must agree. P(k) is the last processed quote at or before
  T−k seconds. Previous is the immediately preceding processed quote, even if two
  timestamps match. The trigger price is excluded from these comparisons.
  At the 31-second anchor require at least 50 observations including that anchor
  and at least 30 seconds since the first observation. Require an anchor no more
  than two seconds early and no gap over two seconds through the decision.

The green count, EMA, momentum and drift come from the engine at decision time.
The price calculations use its existing quote window and integer paise.
A candidate is recorded even when its switch is off. A veto denies the BUY before
execution. The full engine decides whether there is another opportunity.

## Gate B, four comparisons with selective replay

| Case | 1D | 2C |
| --- | --- | --- |
| R0 | Off | Off |
| R1 | On | Off |
| R2 | Off | On |
| R3 | On | On |

The case labels belong to this study only. All 176 recordings contribute to
each policy, giving 704 results. The runner makes the following decisions.

1. For Astra, verify the Gate C2.1 plan, the original C1.3 session and workbook,
   the trading settings, rule hashes, tick data and APPLE permissions. Rebuild
   each decision's price history only through its entry tick. If either veto
   would match, rerun R0, R1, R2 and R3 on that recording. A missing or
   inconsistent reference also triggers four replays. Unchanged recordings
   use the verified baseline for all four policies.
2. For each additional recording, run R0 with both switches off. Record both
   candidate matches on every eligible APPLE decision. If either would block
   an opportunity, run R1, R2 and R3 independently. Otherwise reuse R0.
3. This works because the only possible first change is a veto of an existing
   permission. Replaying the entire affected session retains later entries,
   changed quantities, filled exits and costs.

Keep the original GateC21/20261215_170926_470144 plan and the GateC13/20261215_044830_226045
baseline sessions and workbooks in place. If a new run cannot verify these
references, it requires more replays. Resume refuses changes to already used
evidence. Changes to the frozen source recordings or rule files stop the study.

On the reviewed data, 146 Astra sessions qualify for reuse, three need four
replays each and 27 additional sessions need at least R0. That means 39 full
replays plus three for every additional recording with a match. Four further
matches would bring the count to 51. No recording IDs determine eligibility.

The 149 Astra files and 27 additional selected historical files are listed in
`gate_apple_sources.csv` by original study ID, path relative to LiveTickPrice, side
and SHA-256. Both groups have already been studied. Neither supplies independent
forward evidence. There are 94 CE and 82 PE recordings. Capital and state restart
independently every time. Each uses INR 300,000, 5% daily and 10% per trade,
two lots for the first trade, a 12-point stop and one extra point plus charges
for sizing. The TP1 ratchet has zero allowance. Exit, permission, sizing and retry
logic otherwise follow the same frozen baseline. There is no broker connection.

## Reading the output

Share `Desktop\BotResults\GateApple\<dated run>\GateApple_analysis.zip`.
Each case has session checkpoints. Only fresh replays create workbooks.
Archived R0 uses the original C1.3 workbook. An unchanged variant refers
to its R0 workbook. The ZIP includes the plan and CSV evidence.

* In `sessions.csv`, `origin` is `replay`, `archive` or `reuse_R0`. The `selection`
  field explains the choice. `workbook_policy` and `config_hash` identify the
  underlying evidence. `policy` and `comparison_config_hash` identify the
  comparison. Count only `replay` rows when evaluating fresh replay time.

* Start with `comparison.csv` for R0 against R3, cohort All, side All. Scope APPLE
  measures the target rule. Scope All includes every subsequent trade, including
  other entry rules. Other rows separate the two historical groups and CE/PE.
  Comparisons also show each standalone test versus R0 and R3 versus each
  standalone test. Aggregates overlap, so do not sum these rows.
* A material loss is an entire position that missed TP1 and lost at least one
  gross point. `material_points_saved` is the decrease in that loss magnitude
  across actual replays. `delta_net_points` includes fees, replacements and wins.
  Gross loss points are signed negative. Pre-TP1 loss magnitudes are positive.
  Each position contributes the summed P&L of its sales divided by original
  quantity. INR P&L retains the actual sizes. `delta_net_ex_best_day` removes
  the largest positive daily change in net points.
* Slow TP2 means more than 10 seconds from TP1 to TP2. Strong means at least
  two net points. Retention requires the same recording and engine tick.
  `trade_changes.csv` shows missing, added, resized and changed trades.
* Each case's `apple_decisions.csv` shows the inputs, both matches, actual veto,
  execution and the next actual entry after a veto. This entry can use another
  rule or be shared by several vetoes. Never sum these follow-up rows as savings.
  Cross-check `position_points.csv`, entry sizing, exit legs and TP1 ratchets.
  `sessions.csv` includes flat runs. `summary.csv` splits first and later trades.
