# Three-zone position sizing

Enable **Three-zone sizing** under Risk Management before starting a paper session. The review dialog shows the frozen state. Uncheck it for the ordinary sizing path. The separate file-only APPLE 1D and 2C switch still controls those vetoes.

All parameters are in `risk.zone_sizing` in `config/defaults.py`. The defaults are disabled, INR 0 extra cash, a 50% fraction for C and one additional point for the risk estimate. Historical research runners require zones off to keep the original comparisons separate.

## Before each BUY

1. Existing permission and veto rules decide whether the BUY is eligible. Working BUY rechecks never recalculate zone entitlement. Each new attempt gets a fresh decision.
2. The first actual position uses ordinary cash and the existing first-position cap, irrespective of zone. A denied opportunity does not count. A first fill clears preceding APPLE veto history.
3. Later R146, P150 and high-quality APPLE entries qualify for A. Later CWPR C and APPLE outside the favorable group receive C. Other permitted entries use B.
4. Favorable APPLE requires no APPLE veto in the last 75 seconds since the previous BUY and a valid 30-second move from zero up to, excluding, five entry ATRs. A also requires valid 180-second recovery efficiency of at least 16%. Missing efficiency cannot qualify for A. Missing move or ATR gives C.
5. Size in whole lots using the adverse price and the frozen charge schedule. For an entry of 200 and stop at 188, the paper sizing estimate is 187. The stop and exits do not change. A live reference sell limit already includes its gap.
6. A may use extra premium cash up to its configured reserve. B uses ordinary cash. C receives the smaller of the fraction of ordinary permitted lots rounded down and the quantity supported by the original daily allowance. A zero after rounding skips that entry. The ordinary risk halt remains authoritative.
7. Apply the existing restrictions and check the absolute ceiling again before committing. An approval can shrink, never grow. The fraction is applied to ordinary capacity each time, never compounded on the previously approved number.

## Capital accounting

Paper dummy capital is ordinary capital. The enabled special reserve is additional simulated funding. For INR 300,000 ordinary and INR 100,000 reserve, the funded dashboard basis is INR 400,000 while a 5% daily limit stays INR 15,000 and 10% per trade stays at most INR 30,000. The reserve cannot authorize a daily extension. An estimate cannot guarantee the realized exit price.

In the locked live reference, available broker cash already includes any funded reserve. With a nonzero special reserve, set the explicit `live_ordinary_capital` ceiling. The opening risk basis uses the smaller of this ceiling and available cash. Adding the reserve to reported broker cash is forbidden. Each bot must have its own funded entitlement.

## Evidence

The paper Entry Sizing sheet records the zone, ordinary and zone lot ceilings, final lots, cash used from the reserve including estimated costs, adverse estimate and remaining headroom. The stream permission evidence carries the plan. Actual fills determine the executed quantity. No zone supplies an additional entry slot or alters partial BUY cancellation, protection or settlement.

## Gate F3.2 paper observations

Select **Observe F3.2 zones** in Forward Test → Risk Controls before starting
a file, serial or live paper session. Uncheck it to restore ordinary reporting.
The default is off. The switch is independent of **Three-zone sizing** and
the file-only APPLE veto setting. Headless paper runs use the same frozen
`risk.zone_sizing.f32_observation.enabled` from `config/defaults.py`.
STREAM_LIVE cannot enable these observations.

The **Zone Observations** sheet has one row per observed initial fill. Join
on position ID or entry decision ID. The decision timestamp is the original
permission time, even when a BUY fills later. `basis=sizing` uses the existing
allocation plan. `basis=reference` applies the F1 classifier to a copy of
the original inputs on the writer when allocation is off. In both cases
only the ordinary trading workflow decides the actual quantity and exits.

* First trades stay FIRST. Near-high P and rising A55 move from B to proposed A.
* For a C APPLE with a 30-second gain of at least five ATR, propose B if
  efficiency is at least 12.5% or if three of the five earlier readings
  qualified and the exhaustion screen was clear. Missing evidence cannot
  justify a promotion. The earlier readings use their own ATRs 12 to 8
  seconds before the decision. Exhaustion requires a median of at least
  four up moves out of ten and current ATR at least the earlier median.
* For a C APPLE with a prior veto, progress from zero up to five ATR
  (exclusive) and efficiency below 16%, flag post_veto_weak for at least
  five veto decisions or nonpositive 180-second drift. Keep the C label.
  Vetoes count new APPLE decisions in the last 75 seconds since the last
  first fill. Working BUY rechecks neither increment the count nor replace
  the snapshot. A block or an unfilled attempt produces no execution row.

The existing bounded telemetry queue owns classification, formatting and
writing after the order workflow returns. `ENTRY_ANALYSIS.analysis_telemetry.f32`
contains the comparison. The live paper exit evidence header records the
observation setting separately. Check the Run Metadata fields `f32_rows`
and `entry_diagnostics_complete` against the number of unique opened positions.
Missing observations must be excluded from calibration. Queue pressure or
a diagnostic fault can lose evidence without delaying an order. The report
configuration hash includes the switch. Open-position recovery compatibility
ignores only the observational section, preserving sizing and risk checks.
The archive runners still enforce their original source and config hashes.

Run the offline regression tests with
`python -B -m unittest myQuant.tests.test_zone_observation myQuant.tests.test_zone_sizing myQuant.tests.test_gate_f22 myQuant.tests.test_gate_f23b`.
