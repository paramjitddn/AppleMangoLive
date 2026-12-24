# Percentage units in myQuant

The intended convention for user-facing percentage values is percentage points: 5.0 means 5%, 0.05 means 0.05%, and 100.0 means 100%. Divide by 100 to convert percentage points to a fraction for arithmetic. Ratios, multipliers and normalized indicators use their own documented units and are not percentages merely because they are between 0 and 1.

## Current configuration and legacy exceptions

The project is not yet fully standardized. Existing configurations and engine paths use both units. Do not change values without changing every consumer and migrating persisted configurations.

| Configuration | Current units | Example |
| --- | --- | --- |
| `risk.risk_per_trade_percent` | Percentage points | `5.0` = 5%; `0.0` disables this cap |
| `risk.daily_loss_limit_percent` | Percentage points | `5.0` = 5% of starting available capital |
| `risk.gst_percent`, `commission_percent`, `stt_percent`, `exchange_charges_percent`, `stamp_duty_percent`, `sebi_charges_percent`, `ipft_percent` | Percentage points | `0.15` = 0.15% of SELL premium for STT |
| `risk.asl_tp1_risk_reduction_pct`, `SL_position_size_pct`, `bsl_precursor_level*_keep_size_pct` | Percentage points | `75.0` = 75% |
| `risk.support_resistance.entry_tolerance_percent` | Percentage points | `25.0` = 25% |
| ATR change and momentum quality thresholds expressed as percent | Percentage points | `-15.0` = -15%; `50.0` = 50% |
| `risk.tp_percents` | **Legacy fractions** | `[0.50, 0.50]` = 50% / 50%; GUI displays 50 / 50 |
| `strategy.noise_filter_percentage` | **Legacy fraction** | `0.0001` = 0.01%; GUI displays 0.01 |
| `entry_filter.layer6_minimum_threshold.minimum_pct` | **Legacy fraction** | `0.30` = 30%; configuration validation enforces 0–1 |

The profit-leg fractions are used by the position manager to calculate exit quantities. Converting `[0.50, 0.50]` to `[50.0, 50.0]` in the defaults alone would alter trade exits dramatically. `tp_percentages` in a saved position or recovery checkpoint is an internal fractional representation. The output of rule metrics and normalized ratios, and existing CSV threshold values, must retain their separately defined units.

## Standardization requirements

A complete change requires an explicit versioned configuration migration, with old unversioned configs interpreted using their original fractional units. Change defaults, all GUI and serialization boundaries, validation, report output and engine consumers together; keep checkpoint recovery and old input files compatible. Add regression tests covering default and legacy configurations, 50/50 exits, fractional GUI display, both sizing caps, taxes and checkpoint restoration. Do not infer units from numeric magnitudes: 0.5 can mean 0.5% or a 50% fraction.

The active per-trade sizing default is defined in `config/defaults.py`; inspect that file for its current value. Existing GUI sessions may retain values captured at initialization, so restart the GUI and verify the configuration review when changing defaults.

## Angel One intraday NSE options

The [Angel One options schedule](https://www.angelone.in/exchange-transaction-charges)
and [NSE levies](https://www.nseindia.com/static/invest/first-time-investor-sebi-turnover-fees-stt-other-levies)
are the reference for the defaults. The standard plan uses ₹20 per executed order.
Exchange, SEBI and IPFT charges apply on both sides. GST applies to these three
items and brokerage. Stamp duty applies to BUY premium and STT to SELL premium.

Use the frozen schedule for the entire run. Replaying older data with today's
schedule estimates present costs. For actual historical costs supply the
corresponding schedule before freezing, including the STT change on 1 April
2026. Rebuild old configs from defaults. The old rates and the flat live charge
estimate are obsolete. Check the account plan and settlement rounding against
contract notes before relying on estimates for live trading.
