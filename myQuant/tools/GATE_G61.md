# Gate G6.1 — preliminary lot reconciliation

This check is specific to the completed G6 run `20261221_131441_151248`.
G6 still reports `DIFFERENCES`. G6.1 records `RECONCILED` separately only
when the original 11 preliminary differences are fully explained.

From AppleMango, repeat the read-only verification with

```powershell
python -B -m myQuant.tools.gate_g61
```

Keep the G6 engine version, frozen settings, rules, recordings, reference
archives and checkpoints available. G6.1 reuses G6's input verification,
checkpoint validation and full event comparison. It starts no simulation.
A changed plan, failed comparison or missing evidence stops verification.

## Evidence

- The F38-B reference inherited E108 from F34C and D20 from F34B. Both
  recorded a zero special reserve. G6 configured INR 100,000 for every
  recording. Ordinary capital was INR 300,000 for both implementations.
- For each of 1,003 positions, recompute the initial cash and stop-based
  limit including fees, then apply the one-point sizing allowance and
  the risk ceiling based on ordinary capital. Each request must match its
  own funding basis. All 14 legacy trades must use zero actual reserve.
- Require the exact original list of 11 differences, including ticks,
  occurrences and both values. All other G6 comparisons and totals must
  agree. This exception cannot authorize a future run.

The one-time `--report` option writes `summary.json` and
`preliminary_sizing.csv` under `Desktop/BotResults/GateG61/20261221_131441_151248`.
The CSV includes eight reconciled E108 rows and six D20 rows, three
reconciled and three matching controls. An existing folder is preserved.
Use the command without `--report` for subsequent checks.
