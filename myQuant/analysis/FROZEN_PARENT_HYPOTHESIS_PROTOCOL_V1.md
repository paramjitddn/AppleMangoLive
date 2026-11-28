# Frozen Parent Hypothesis Protocol V1

Status: FROZEN

Purpose: use the unrestricted `noRulesBase` completed-position dataset only to
propose broad entry-parent hypotheses for full event-driven serial replay.

## Non-negotiable interpretation

- Workbook filtering is descriptive hypothesis generation, never projected P&L.
- Only a full serial replay using the same bot, raw source files, configuration,
  rules and exits can produce projected performance on known files.
- Every proposed parent must be replayed independently. The completed trades
  retained by this analysis are not assumed to be the trades a new stack will
  produce.

## Fixed analysis unit and outcome

- Unit: one closed position, with all exit legs aggregated.
- Primary outcome: `term_signed_points_used`.
- Position rupee P&L is reported only as context because historical lot sizes vary.
- Large loss: position points `<= -5`.
- Standalone BSL: terminal class `BSL` and zero TP1 rows.
- Range convention: minimum inclusive and maximum exclusive, `[low, high)`.

## Parent discovery constraints

- Minimum descriptive sample: 300 positions.
- At least 45 source workbooks and all available calendar months must be represented.
- Only fields supported by the runtime EntryRules contract are eligible.
- Parent rows contain either one broad metric range or two broad ranges from
  different metric families.
- Range endpoints are generated from fixed natural steps and global 5-percentile
  landmarks. Hand-picked precision is prohibited.
- First-entry spacing is not used as a primary parent dimension because runtime
  spacing is intentionally ignored for the first entry.
- Sizing and exit-management optimization are outside this protocol.

## Ranking lens

Candidates are ranked descriptively using:

- gross winning points (profit pool),
- gross losing points,
- pre-charge net points and point profit factor,
- month and source-file breadth,
- large-loss and standalone-BSL rates,
- positive-tail versus large-loss-tail balance,
- boundary perturbation stability,
- whether a simple secondary metric slice appears capable of concentrating loss
  with limited winning-gross sacrifice.

The last item is only a parent-potential diagnostic. It does not authorize an
avoid rule without a replay of the parent followed by a new loss map.

## Promotion sequence

1. Generate broad hypotheses from `noRulesBase` under this protocol.
2. Run each parent through a full serial replay with only the general unmatched
   entry avoid active.
3. Reject parents whose actual replay has dispersed losses or negative gross edge.
4. For surviving parents, map losses from that parent's own replay.
5. Add one targeted avoid at a time and rerun the complete event path.
6. Reduce transactions only after positive pre-charge performance is established.
7. Keep position sizing fixed until the metric stack passes chronological validation.

Any change to these rules requires a new protocol version and an explicit reason.
