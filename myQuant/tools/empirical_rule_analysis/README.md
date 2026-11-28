# Empirical rule analysis

This command provides one repeatable analysis path for serial forward-test workbooks. It validates the rule snapshot embedded in every workbook, caches position extraction, summarizes realized performance, ranks the next metric layer, checks overlap with accepted rules, and compares serial entry paths when a prior run is supplied.

## Run from a configuration file

```powershell
python -m tools.empirical_rule_analysis --config tools/empirical_rule_analysis/example_config.json
```

Paths in the configuration may be absolute or relative to the current working directory. The default cache is `.empirical_rule_cache` beside the results folders so sibling runs reuse unchanged workbook extractions.

## Important inputs

- `results_folder`: Folder containing the result `.xlsx` files.
- `expected_entry_rule_ids`: Exact enabled entry-rule IDs expected in the workbook snapshots and realized positions.
- `expected_config_hashes`, `expected_entry_rules_hashes`, `expected_avoid_rules_hashes`: Optional allowed hashes. Integrity fails if any workbook differs.
- `projected_cohort`: Optional projected positions, rupee metrics, point metrics (`gross_profit_points`, `gross_loss_points`, `gross_points`, `fees_points`, `net_points`), and `profit_factor`.
- `parent_bounds`: Half-open metric bounds. A null endpoint is unbounded.
- `accepted_rule_csv`: Accepted EntryRules CSV used for conservative hyper-rectangle overlap checks.
- `min_final_pnl`, `min_sample`: Candidate acceptance requirements.
- `allow_time`: When false, entry time is excluded from metric bins and candidate ranking.
- `candidate_grids`: Optional boundaries or explicit `[low, high]` ranges by metric.
- `prior_results_folder`: Optional prior serial replay for paired entry-path and shared-position state-divergence analysis.

Every metric range uses `[minimum, maximum)`. Candidate ranges are generated only for metrics that can be written back to the Entry/Avoid CSV schema; derived telemetry remains available in `metric_bins.csv` for diagnosis. Candidate overlap is marked `NON_OVERLAP` only when disjointness from every enabled accepted rule can be proven from supported bounds; otherwise it is marked `OVERLAP`.

Candidates are static cohort projections, not replay results, and are labelled `STATIC_ONLY`. `QUALIFIED` requires the minimum sample and P&L, complete coverage of the parent's observed months, and proven non-overlap. When none qualify, `next_layer_alternatives.csv` contains explicitly labelled `RESEARCH_ONLY` options for the next empirical replay.

## Direct command-line use

```powershell
python -m tools.empirical_rule_analysis `
  --results-folder "C:\results\NewParent1030Broad" `
  --expected-entry-rule-id ENTRY_PARENT_MDL10_30_SH35_110_EMA040_075 `
  --parent-bound momentum_delta_last3:10:30 `
  --parent-bound adverse_points_session_high:35:110 `
  --parent-bound entry_ema_gap_signed:0.40:0.75 `
  --accepted-rule-csv "config\empirical_entry_rules\Entry\EntryRulesAv203RatCT.csv" `
  --min-final-pnl 50000 `
  --min-sample 20 `
  --no-allow-time
```

Hash arguments can be repeated when more than one known snapshot is acceptable. JSON arguments accept either a file path or an inline JSON object.

## Outputs

The output directory contains:

- `summary.json`, `integrity_summary.json`, and `report.md`;
- `file_integrity.csv`, `positions.csv`, and `analyzed_positions.csv`;
- `monthly.csv`, `side.csv`, `exit_family.csv`, `exit_combination.csv`, and `entry_sequence.csv`;
- `loss_concentration.csv` and `session_concentration.csv`;
- `metric_bins.csv`, `candidate_ranges.csv`, `candidate_monthly.csv`, `qualified_alternatives.csv`, `research_alternatives.csv`, and `next_layer_alternatives.csv`;
- `projection_vs_realized.csv`;
- `paired_run_summary.json`, `paired_run_divergence.csv`, and `paired_run_shared_position_drift.csv` when a prior run is supplied. The summary decomposes net change into entry-membership change and quantity/outcome drift at shared entry timestamps;
- `paired_run_static_summary.json`, `paired_run_static_divergence.csv`, and `paired_run_static_shared_position_drift.csv`, comparing the current replay with the prior run filtered through the current parent bounds.

The cache manifest records each resolved workbook path, byte size, nanosecond modification time, SHA-256, extractor schema version, and derived cache key. A workbook is reparsed when this identity or the extractor schema changes, or when its cached payload is missing/corrupt. Cache payload and manifest writes are atomic within a run.

Point totals normalize each position's aggregate P&L by that position's total executed quantity, then sum the resulting position-level points. `gross_loss_points` is reported as a positive magnitude; `gross_points` is gross profit points minus gross loss points. Fees and net points use the same per-position quantity normalization. These totals are position-point sums, not rupee totals or quantity-weighted points across positions.

An explicit `No trades executed` result is a valid zero-position workbook and produces an informational warning, not a schema failure. A workbook that has neither the trade header nor that explicit marker fails integrity.
