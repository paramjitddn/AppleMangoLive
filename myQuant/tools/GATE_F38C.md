# Gate F3.8C — PARENT and APPLE protection

This sequential FILE_PAPER study uses the completed F37-C archive in `Desktop\BotResults\GateF37C\20261220_203544_800932`. It leaves the GUI, defaults, rule CSVs and broker paths unchanged.

## Start and resume

Start a new batch in PowerShell.

```powershell
Set-Location -LiteralPath "C:\Users\user\projects\AppleMango"
python -B -m myQuant.tools.gate_f38c
```

Press Ctrl+C once to pause after saving the current session. A second interrupt or power loss can leave the current session incomplete. From the same project directory resume with

```powershell
python -B -m myQuant.tools.gate_f38c --resume-latest
```

The shortcut selects the newest unfinished dated folder under `Desktop\BotResults\GateF38C`. It exits when no such folder exists. Use `--resume "path-to-dated-folder"` to choose a particular batch. Use `--check` alone for read-only preflight or combine it with a resume flag to compare the plan. The actual resume validates each saved session and workbook before reuse. Leave historical archives, source recordings, checkpoints and saved workbooks in place. Run one process per batch. Changes to inputs or policy invalidate resume.

## Four cases

| Policy | Weak Zone B PARENT | Unconfirmed Zone C APPLE |
|---|---|---|
| F38-Base | F37-C | F37-C |
| F38-A | Veto | F37-C |
| F38-B | Veto | 25% of ordinary lots, rounded down |
| F38-C | Veto | Veto |

The frozen F37-C policy still decides prior permissions and PARENT promotion. First entries retain the two-lot ceiling. Ordinary capital is ₹300,000, the special reserve is ₹100,000 for eligible A trades, the opening daily allowance is ₹15,000 and the per-trade ceiling is ₹30,000. Existing stops, one-point sizing buffer and exits remain unchanged. The research overlay applies only to the following new entry permissions.

- **PARENT** must remain in B. Price fell between the quotes at or before 30 and 10 seconds before entry, then rose from the latter to the preceding tick. Both price windows exclude the decision tick. Green count is at most four, momentum quality at most 40, its three-observation change is nonpositive and the three-observation ATR slope is positive.
- **APPLE** must be in C with an absent recovery and momentum quality of at least 50. The shared measurement requires a 30-second rise of at least five ATR, 180-second recovery efficiency below 12.5% and zero qualifying prior readings at 12, 11, 10, 9 and 8 seconds. Missing history cannot count as zero. B sizes from ordinary lots before the existing C ceiling. A sub-lot allocation follows the ordinary zero-lot block.

## Evidence

The runner checks the 180 historical sessions, 1,006 positions and the four PARENT and seven APPLE candidates. It identifies candidates from pre-entry measurements. Aggregate outcomes are checks on the archived baseline only. Each affected replay starts at tick one. The initial estimate is 18 fresh replays on 11 recordings. If a veto exposes another qualifying opportunity, the runner checks that actual path before sharing it between policies. Reused sessions retain their physical origin, workbook configuration and timestamps.

The completed archive is `Desktop\BotResults\GateF38C\<run>\GateF38C_analysis.zip`. A partial archive does not mark a run complete.

- `overall.csv` and `comparison.csv` include the original 176 sessions and the four supplementary recordings separately. Use scope `all` for whole-path effects. The parent and apple scopes track the original candidate identities. Other changes, including new replacements, fall under `other`.
- `interventions.csv` lists matching opportunities with their policy action, inputs and next entry. An entry occurring later may already have existed in the comparison policy. Check `replacement_entries.csv` for actual additions and omissions.
- `matched_positions.csv` matches recording, entry tick, entry rule and price. Original slow and fast TP2 and profitable CTS2 retention are counted separately from newly created winners. Equal-leg gross points, quantity-weighted gross points, after-cost points, fees and rupees are separate measures.
- `sessions.csv`, `paired_sessions.csv`, `positions.csv` and `exit_legs.csv` support reconciliation. Drawdown uses settled legs. Summed estimated risk represents exposure across trades. Each entry is checked against its own remaining budget.
