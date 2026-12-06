# Seven recurring test errors

These are the seven errors reported in the Python 3.11 execution-foundation
baseline. They were reproduced individually before the fixture fixes below.
They are test and analysis fixtures, not seven observed trading-session failures.

| # | Test | Cause | Fix |
|---|---|---|---|
| 1 | `DevelopmentLogCompactionTests.test_avoid_block_log_keeps_evidence_without_full_funnel` | The test bypassed strategy initialization with `object.__new__`, leaving `_preentry_market_window` unset. | Give the test a real `PreentryMarketWindow`, as normal strategy initialization does. |
| 2 | `DevelopmentLogCompactionTests.test_repeated_avoid_block_is_deduplicated_by_market_snapshot` | The same incomplete strategy fixture lacked `_preentry_market_window`. | Initialize the same market-window dependency in this test. |
| 3 | `EmpiricalRuleAnalysisTests.test_candidates_are_csv_enforceable_and_research_is_explicit` | Its hand-built positions omitted `commission_points`, which `pnl_stats` expects. `frame.get()` therefore returned a scalar, and `.fillna()` failed. | Supply commission points consistent with gross and net points in the fixture. |
| 4 | `EmpiricalRuleAnalysisTests.test_paired_summary_contains_performance_deltas` | The paired positions fixture omitted `commission_points`. | Add the field and keep the prior case's gross/net points consistent with its currency P&L. |
| 5 | `EmpiricalRuleAnalysisTests.test_paired_summary_detects_quantity_drift_at_shared_timestamp` | The paired positions fixture omitted `commission_points`. | Supply the fee points for the position; the two quantities retain the same per-unit points. |
| 6 | `EmpiricalRuleAnalysisTests.test_paired_summary_preserves_duplicate_timestamp_occurrences` | The duplicate-position fixture omitted `commission_points`. | Supply the fee points for both positions. |
| 7 | `GitHubContractPreparationTests.test_prepare_resolves_and_validates_one_exact_contract` | A fixed 6 October 2026 derivative was checked against the real current date, so the positive test eventually used an expired contract. | Freeze both the contract-validation clock and snapshot-freshness clock to 1 October 2026. The separate expired-contract rejection test remains in place. |

The four analysis fixes supply the normal extracted-position schema rather
than treating unavailable commission points as zero. Callers constructing
their own frames must continue to provide the required point fields.

Run the affected tests from the repository root:

```powershell
py -3.11 -B -m unittest -q myQuant.tests.test_development_log_compaction myQuant.tests.test_empirical_rule_analysis myQuant.tests.test_github_cloud_paper
```
