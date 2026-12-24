# Gate F2.3B | Graduated APPLE sizing

Run from the AppleMango root in PowerShell. This tool is sequential, offline and restricted to protected FILE_PAPER. Keep the F1, F2.2, and original GateE1/Inputs_176 directories in place.

```powershell
Set-Location -LiteralPath 'C:\Users\user\projects\AppleMango'
python -B -m myQuant.tools.gate_f23b --check
python -B -m myQuant.tools.gate_f23b
```

The first command with --check validates the plan without replay or output. Omit that check for a normal start. To pause, press Ctrl+C once and wait for the active session to be verified and checkpointed. After a shutdown only the unfinished recording needs to restart. Resume from the newest unfinished timestamped folder with

```powershell
python -B -m myQuant.tools.gate_f23b --resume-latest
```

Use --resume-latest --check to check progress or --resume "full dated folder" for a specific run. Use the same --output folder for a custom location. A completed archive is skipped. Interrupted packaging is rebuilt from verified checkpoints. Run a single instance at a time.

## Four policies

The references are F1_Z0 from GateF1/20261218_115231_249147 and F2B from GateF22/20261219_004546_764835. All use INR 300,000 ordinary capital, no special reserve, a 5% daily limit, 10% per-trade budget, first-trade ceiling of two lots, and a 12-point stop plus one sizing point. The Zone C budget cannot exceed the opening loss allowance. The same engine enforces whole-lot rounding, permissions, cash, costs, exits and risk limits.

These changes apply only to non-first, otherwise permitted APPLE entries with a 30-second rise of at least five ATRs and recovery efficiency below 12.5% over 180 seconds. As in F2.2, count the earlier five-ATR readings 12, 11, 10, 9 and 8 seconds before the decision.

| Earlier hits | F1_Z0 | F2B | F23A | F23B |
|---|---|---|---|---|
| 0 | 50% | Veto | 25% | 25% |
| 1–2 | 50% | 50% | 50% | 50% |
| 3–5, screen clear | 50% | 75% | 75% | 75% |
| 3–5, screen matched | 50% | 75% | 75% | 50% |

The screen matches when the median count of strictly upward changes in the preceding ten changes at those five anchors is at least four AND current ATR is at least the median ATR of those anchors. Count flat changes in the denominator. Use the last quote at or before each anchor, with input ending on the decision tick. Missing screen inputs keep F23B at 50%. Percentages are ceilings on ordinary lots. A zero-lot permission is handled by the engine. All other rules keep their original behaviour.

These thresholds were selected using the historical recordings. These comparisons measure the full trading workflow on that same sample. They cannot establish independent predictive performance.

## Reuse and evidence

The runner validates source and code hashes, rules, risk settings, recorded positions, workbook hashes and settled fills. It reuses a complete source path only if the new policy makes the same sizing decisions throughout it. F23B can reuse F1 for an exception-only session, F2B for an unchanged persistent path, or F23A when the actual quarter-size path needs no exception. Changes in an earlier quantity may create new opportunities. Every necessary replay starts at tick one. The first plan requires nine F23A replays and one mixed F23B replay, plus any newly identified F23B differences.

Share GateF23B_analysis.zip from Desktop/BotResults/GateF23B/<run>. The four policy directories include the decisions, measurements, sizing, settlements, and positions. Check origin for the actual source workbook. F2A in the origin column means that the archived F2B policy reused its veto-only result. The session zone_c_fraction is the frozen default. See apple_decisions.applied_fraction for the effective per-opportunity Zone C fraction. Compare F23B with F23A to isolate the exception. Compare F23A with F2B to measure the 25% sizing versus veto policy.

The comparison folder includes all six pairings, matched and replacement positions, material losses, costs, slow TP2 retention and drawdowns. Net points use settled net P&L divided by initial quantity. Material means no TP1 and at least one gross point lost. Slow TP2 means over ten seconds from TP1 to TP2. Marked drawdown includes estimated closing fees on remaining units at recorded prices. Worst loss from start measures the deficit relative to opening capital. The first matching timestamp and price is used for repeated exit quotes. These estimates exclude depth, slippage and broker latency.

## Offline developer checks

```powershell
python -B -m unittest myQuant.tests.test_gate_f23b.TestGraduated
$env:GATE_F23B_ARCHIVE_CHECK = '1'
python -B -m unittest myQuant.tests.test_gate_f23b.TestArchive
Remove-Item Env:\GATE_F23B_ARCHIVE_CHECK
```

The optional integration check validates the full archive, then runs two affected recordings in a temporary folder and exercises pause, resume, tampering, path reuse and packaging.
