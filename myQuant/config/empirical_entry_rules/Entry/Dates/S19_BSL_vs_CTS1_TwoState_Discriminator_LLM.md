# S19 BSL-vs-CTS1 Two-State Discriminator

## Run status

- Input rows: 11,884
- Exit reason column: `final_exit_norm`
- Negative / violent outcome(s): BSL
- Positive / quiet outcome(s): CTS1
- Contrast rows: 3,370
  - Negative: 276 (8.19%)
  - Positive: 3,094 (91.81%)
- Contrast sessions: 57
- Complete path rows inside contrast: 3,343 (99.20%)
- Definitions evaluated: 1,334
- Reversal candidates: 279
- Exhaustion candidates: 0
- Path diagnostic rows: 238

## Whole contrast baseline

| cohort_label | decision_label | contrast_trades | negative_n | positive_n | negative_rate_pct | positive_rate_pct | negative_lift_vs_contrast | positive_lift_vs_contrast | negative_capture_pct | positive_capture_pct | avg_points_cohort | session_count | positive_session_rate_pct |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| __WHOLE_CONTRAST__ = ALL | NEUTRAL_OR_MIXED | 3370 | 276 | 3094 | 8.19 | 91.81 | 1.00 | 1.00 | 100.00 | 100.00 | -1.27 | 57 | 0.00 |


## Energetic-reversal candidates — deployable predictor side

| cohort_label | decision_label | contrast_trades | negative_n | positive_n | negative_rate_pct | positive_rate_pct | negative_lift_vs_contrast | positive_lift_vs_contrast | negative_capture_pct | positive_capture_pct | avg_points_cohort | session_count | positive_session_rate_pct |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| session_phase = PRE_0930 | REVERSAL_BLOCK_CANDIDATE | 72 | 47 | 25 | 65.28 | 34.72 | 7.97 | 0.38 | 17.03 | 0.81 | -7.34 | 36 | 8.33 |
| time_bucket_15m = 09:15 | REVERSAL_BLOCK_CANDIDATE | 72 | 47 | 25 | 65.28 | 34.72 | 7.97 | 0.38 | 17.03 | 0.81 | -7.34 | 36 | 8.33 |
| entry_adverse_recent_velocity_abs_bucket = VEL_ABS_>=4.00 | REVERSAL_BLOCK_CANDIDATE | 129 | 65 | 64 | 50.39 | 49.61 | 6.15 | 0.54 | 23.55 | 2.07 | -6.15 | 38 | 10.53 |
| entry_ema_gap_direction = FAST_ABOVE_SLOW AND entry_adverse_recent_velocity_abs_bucket = VEL_ABS_>=4.00 | REVERSAL_BLOCK_CANDIDATE | 125 | 63 | 62 | 50.40 | 49.60 | 6.15 | 0.54 | 22.83 | 2.00 | -6.19 | 38 | 10.53 |
| entry_ema_gap_signed_bucket = EMA_SIGNED_>=1.00 | REVERSAL_BLOCK_CANDIDATE | 213 | 92 | 121 | 43.19 | 56.81 | 5.27 | 0.62 | 33.33 | 3.91 | -5.27 | 48 | 6.25 |
| entry_ema_gap_abs_bucket = EMA_ABS_>=1.00 AND entry_ema_gap_signed_bucket = EMA_SIGNED_>=1.00 | REVERSAL_BLOCK_CANDIDATE | 213 | 92 | 121 | 43.19 | 56.81 | 5.27 | 0.62 | 33.33 | 3.91 | -5.27 | 48 | 6.25 |
| entry_ema_gap_abs_bucket = EMA_ABS_>=1.00 | REVERSAL_BLOCK_CANDIDATE | 214 | 92 | 122 | 42.99 | 57.01 | 5.25 | 0.62 | 33.33 | 3.94 | -5.23 | 48 | 6.25 |
| entry_ema_gap_abs_bucket = EMA_ABS_>=1.00 AND entry_ema_gap_direction = FAST_ABOVE_SLOW | REVERSAL_BLOCK_CANDIDATE | 214 | 92 | 122 | 42.99 | 57.01 | 5.25 | 0.62 | 33.33 | 3.94 | -5.23 | 48 | 6.25 |
| prior_exit_reason_1 = TP2 AND entry_ema_gap_abs_bucket = EMA_ABS_>=1.00 | REVERSAL_BLOCK_CANDIDATE | 198 | 86 | 112 | 43.43 | 56.57 | 5.30 | 0.62 | 31.16 | 3.62 | -5.30 | 47 | 6.38 |
| prior_tp2 = TRUE AND entry_ema_gap_abs_bucket = EMA_ABS_>=1.00 | REVERSAL_BLOCK_CANDIDATE | 198 | 86 | 112 | 43.43 | 56.57 | 5.30 | 0.62 | 31.16 | 3.62 | -5.30 | 47 | 6.38 |
| entry_atr_bucket = ATR_HIGH_0.50_0.80 | REVERSAL_BLOCK_CANDIDATE | 204 | 84 | 120 | 41.18 | 58.82 | 5.03 | 0.64 | 30.43 | 3.88 | -5.08 | 43 | 4.65 |
| entry_ema_gap_signed_bucket = EMA_SIGNED_>=1.00 AND entry_ema_fast_slope_points_bucket = STRONG_UP_>=0.10 | REVERSAL_BLOCK_CANDIDATE | 157 | 68 | 89 | 43.31 | 56.69 | 5.29 | 0.62 | 24.64 | 2.88 | -5.37 | 47 | 8.51 |
| entry_ema_gap_abs_bucket = EMA_ABS_>=1.00 AND entry_ema_fast_slope_points_bucket = STRONG_UP_>=0.10 | REVERSAL_BLOCK_CANDIDATE | 158 | 68 | 90 | 43.04 | 56.96 | 5.25 | 0.62 | 24.64 | 2.91 | -5.32 | 47 | 8.51 |
| entry_atr_bucket = ATR_HIGH_0.50_0.80 AND entry_ema_gap_direction = FAST_ABOVE_SLOW | REVERSAL_BLOCK_CANDIDATE | 200 | 81 | 119 | 40.50 | 59.50 | 4.95 | 0.65 | 29.35 | 3.85 | -5.01 | 43 | 4.65 |
| entry_atr_bucket = ATR_EXTREME_>=0.80 | REVERSAL_BLOCK_CANDIDATE | 43 | 30 | 13 | 69.77 | 30.23 | 8.52 | 0.33 | 10.87 | 0.42 | -7.96 | 24 | 8.33 |
| entry_atr_bucket = ATR_EXTREME_>=0.80 AND entry_ema_gap_direction = FAST_ABOVE_SLOW | REVERSAL_BLOCK_CANDIDATE | 43 | 30 | 13 | 69.77 | 30.23 | 8.52 | 0.33 | 10.87 | 0.42 | -7.96 | 24 | 8.33 |
| entry_atr_bucket = ATR_EXTREME_>=0.80 AND entry_ema_gap_abs_bucket = EMA_ABS_>=1.00 | REVERSAL_BLOCK_CANDIDATE | 37 | 27 | 10 | 72.97 | 27.03 | 8.91 | 0.29 | 9.78 | 0.32 | -8.18 | 22 | 4.55 |
| entry_atr_bucket = ATR_EXTREME_>=0.80 AND entry_ema_gap_signed_bucket = EMA_SIGNED_>=1.00 | REVERSAL_BLOCK_CANDIDATE | 37 | 27 | 10 | 72.97 | 27.03 | 8.91 | 0.29 | 9.78 | 0.32 | -8.18 | 22 | 4.55 |
| entry_ema_gap_abs_bucket = EMA_ABS_>=1.00 AND entry_adverse_recent_velocity_abs_bucket = VEL_ABS_>=4.00 | REVERSAL_BLOCK_CANDIDATE | 56 | 35 | 21 | 62.50 | 37.50 | 7.63 | 0.41 | 12.68 | 0.68 | -7.41 | 24 | 8.33 |
| prior_exit_reason_1 = TP2 AND entry_atr_bucket = ATR_EXTREME_>=0.80 | REVERSAL_BLOCK_CANDIDATE | 38 | 27 | 11 | 71.05 | 28.95 | 8.68 | 0.32 | 9.78 | 0.36 | -7.95 | 22 | 9.09 |


## Exhaustion / dead-stall candidates — deployable predictor side

_none_


## Fast-snap path diagnostics — characterization only

| cohort_label | decision_label | contrast_trades | negative_n | positive_n | negative_rate_pct | positive_rate_pct | negative_lift_vs_contrast | positive_lift_vs_contrast | negative_capture_pct | positive_capture_pct | avg_points_cohort | session_count | positive_session_rate_pct |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| max_recovery_after_mae_ge_5_bucket = RECOVERY_<0.50 | FAST_SNAP_DIAGNOSTIC | 116 | 116 | 0 | 100.00 | 0.00 | 12.21 | 0.00 | 42.03 | 0.00 | -11.58 | 41 | 0.00 |
| max_recovery_after_mae_ge_4_bucket = RECOVERY_<0.50 | FAST_SNAP_DIAGNOSTIC | 114 | 114 | 0 | 100.00 | 0.00 | 12.21 | 0.00 | 41.30 | 0.00 | -11.61 | 40 | 0.00 |
| first_mae_ge_7_time_sec_bucket = TOUCH_20_45s | FAST_SNAP_DIAGNOSTIC | 162 | 131 | 31 | 80.86 | 19.14 | 9.87 | 0.21 | 47.46 | 1.00 | -10.07 | 44 | 2.27 |
| first_mfe_ge_2_time_sec_bucket = NO_TOUCH AND first_mae_ge_7_time_sec_bucket = TOUCH_20_45s | FAST_SNAP_DIAGNOSTIC | 154 | 125 | 29 | 81.17 | 18.83 | 9.91 | 0.21 | 45.29 | 0.94 | -10.38 | 43 | 2.33 |
| first_mae_ge_7_time_sec_bucket = TOUCH_20_45s AND had_mfe_ge_2_before_mae_ge_7 = FALSE | FAST_SNAP_DIAGNOSTIC | 156 | 125 | 31 | 80.13 | 19.87 | 9.78 | 0.22 | 45.29 | 1.00 | -10.23 | 43 | 2.33 |
| max_recovery_after_mae_ge_5_bucket = RECOVERY_1.00_2.00 | FAST_SNAP_DIAGNOSTIC | 54 | 54 | 0 | 100.00 | 0.00 | 12.21 | 0.00 | 19.57 | 0.00 | -11.82 | 27 | 0.00 |
| first_mae_ge_7_time_sec_bucket = TOUCH_10_20s | FAST_SNAP_DIAGNOSTIC | 63 | 58 | 5 | 92.06 | 7.94 | 11.24 | 0.09 | 21.01 | 0.16 | -11.17 | 27 | 0.00 |
| max_recovery_after_mae_ge_4_bucket = RECOVERY_0.50_1.00 | FAST_SNAP_DIAGNOSTIC | 50 | 50 | 0 | 100.00 | 0.00 | 12.21 | 0.00 | 18.12 | 0.00 | -11.96 | 27 | 0.00 |
| first_mae_ge_7_time_sec_bucket = TOUCH_20_45s AND max_recovery_after_mae_ge_5_bucket = RECOVERY_<0.50 | FAST_SNAP_DIAGNOSTIC | 50 | 50 | 0 | 100.00 | 0.00 | 12.21 | 0.00 | 18.12 | 0.00 | -12.24 | 30 | 0.00 |
| max_adverse_velocity_5s_abs_bucket = VEL_ABS_>=4.00 | FAST_SNAP_DIAGNOSTIC | 100 | 76 | 24 | 76.00 | 24.00 | 9.28 | 0.26 | 27.54 | 0.78 | -9.01 | 27 | 0.00 |
| max_adverse_velocity_10s_abs_bucket = VEL_ABS_>=4.00 | FAST_SNAP_DIAGNOSTIC | 100 | 76 | 24 | 76.00 | 24.00 | 9.28 | 0.26 | 27.54 | 0.78 | -9.01 | 27 | 0.00 |
| max_recovery_after_mae_ge_4_bucket = RECOVERY_1.00_2.00 | FAST_SNAP_DIAGNOSTIC | 48 | 48 | 0 | 100.00 | 0.00 | 12.21 | 0.00 | 17.39 | 0.00 | -12.17 | 24 | 0.00 |


## Slow-stall path diagnostics — characterization only

| cohort_label | decision_label | contrast_trades | negative_n | positive_n | negative_rate_pct | positive_rate_pct | negative_lift_vs_contrast | positive_lift_vs_contrast | negative_capture_pct | positive_capture_pct | avg_points_cohort | session_count | positive_session_rate_pct |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| first_mae_ge_7_time_sec_bucket = NO_TOUCH | DIAGNOSTIC_MIXED | 3059 | 11 | 3048 | 0.36 | 99.64 | 0.04 | 1.09 | 3.99 | 98.51 | -0.38 | 57 | 1.75 |
| first_mae_ge_7_time_sec_bucket = NO_TOUCH AND had_mfe_ge_2_before_mae_ge_7 = FALSE | DIAGNOSTIC_MIXED | 3059 | 11 | 3048 | 0.36 | 99.64 | 0.04 | 1.09 | 3.99 | 98.51 | -0.38 | 57 | 1.75 |
| first_mfe_ge_2_time_sec_bucket = NO_TOUCH AND first_mae_ge_7_time_sec_bucket = NO_TOUCH | DIAGNOSTIC_MIXED | 3050 | 11 | 3039 | 0.36 | 99.64 | 0.04 | 1.09 | 3.99 | 98.22 | -0.38 | 57 | 1.75 |
| first_mae_ge_5_time_sec_bucket = NO_TOUCH | DIAGNOSTIC_MIXED | 2879 | 11 | 2868 | 0.38 | 99.62 | 0.05 | 1.09 | 3.99 | 92.70 | -0.35 | 57 | 3.51 |
| adverse_velocity_0_10_abs_bucket = VEL_ABS_<0.25 AND first_mae_ge_4_time_sec_bucket = NO_TOUCH | DIAGNOSTIC_MIXED | 2584 | 0 | 2584 | 0.00 | 100.00 | 0.00 | 1.09 | 0.00 | 83.52 | -0.27 | 56 | 5.36 |
| first_mae_ge_4_time_sec_bucket = NO_TOUCH | DIAGNOSTIC_MIXED | 2658 | 11 | 2647 | 0.41 | 99.59 | 0.05 | 1.08 | 3.99 | 85.55 | -0.33 | 57 | 5.26 |
| first_mae_ge_3_time_sec_bucket = NO_TOUCH | DIAGNOSTIC_MIXED | 2240 | 11 | 2229 | 0.49 | 99.51 | 0.06 | 1.08 | 3.99 | 72.04 | -0.27 | 57 | 8.77 |
| adverse_velocity_0_15_abs_bucket = VEL_ABS_<0.25 | DIAGNOSTIC_MIXED | 3125 | 131 | 2994 | 4.19 | 95.81 | 0.51 | 1.04 | 47.46 | 96.77 | -0.78 | 56 | 0.00 |
| adverse_velocity_0_10_abs_bucket = VEL_ABS_<0.25 | DIAGNOSTIC_MIXED | 3041 | 119 | 2922 | 3.91 | 96.09 | 0.48 | 1.05 | 43.12 | 94.44 | -0.74 | 56 | 0.00 |
| max_adverse_velocity_10s_abs_bucket = VEL_ABS_<0.25 | DIAGNOSTIC_MIXED | 1971 | 0 | 1971 | 0.00 | 100.00 | 0.00 | 1.09 | 0.00 | 63.70 | -0.07 | 55 | 38.18 |
| max_adverse_velocity_10s_abs_bucket = VEL_ABS_<0.25 AND first_mae_ge_7_time_sec_bucket = NO_TOUCH | DIAGNOSTIC_MIXED | 1971 | 0 | 1971 | 0.00 | 100.00 | 0.00 | 1.09 | 0.00 | 63.70 | -0.07 | 55 | 38.18 |
| had_mfe_ge_2_before_mae_ge_7 = FALSE | DIAGNOSTIC_MIXED | 3333 | 239 | 3094 | 7.17 | 92.83 | 0.88 | 1.01 | 86.59 | 100.00 | -1.21 | 57 | 0.00 |


## Column audit — resolved aliases

| canonical_feature | role | kind | status | source_column | generated_columns |
| --- | --- | --- | --- | --- | --- |
| session_phase | PRE_ENTRY_KNOWN | categorical | OK | session_phase | session_phase |
| time_bucket_15m | PRE_ENTRY_KNOWN | categorical | OK | time_bucket_15m | time_bucket_15m |
| entry_atr | PRE_ENTRY_KNOWN | atr_bucket | OK | entry_atr_bucket | entry_atr_bucket |
| entry_atr_slope_points | PRE_ENTRY_KNOWN | slope_bucket | OK | entry_atr_slope_points_strength_bucket | entry_atr_slope_points_bucket |
| entry_atr_delta_last3 | PRE_ENTRY_KNOWN | slope_bucket | OK | entry_atr_delta_last3 | entry_atr_delta_last3_bucket,entry_atr_delta_last3_sign |
| entry_ema_gap_abs | PRE_ENTRY_KNOWN | ema_abs_bucket | OK | entry_ema_gap_abs_bucket | entry_ema_gap_abs_bucket |
| entry_ema_gap_signed | PRE_ENTRY_KNOWN | ema_signed_bucket | OK | entry_ema_gap_signed | entry_ema_gap_signed_bucket,entry_ema_gap_signed_sign |
| entry_ema_gap_direction | PRE_ENTRY_KNOWN | categorical | OK | entry_ema_gap_direction | entry_ema_gap_direction |
| entry_ema_gap_slope_points | PRE_ENTRY_KNOWN | slope_bucket | OK | entry_ema_gap_slope_strength_bucket | entry_ema_gap_slope_points_bucket |
| entry_ema_fast_slope_points | PRE_ENTRY_KNOWN | slope_bucket | OK | entry_ema_fast_slope_points_strength_bucket | entry_ema_fast_slope_points_bucket |
| entry_ema_slow_slope_points | PRE_ENTRY_KNOWN | slope_bucket | OK | entry_ema_slow_slope_points | entry_ema_slow_slope_points_bucket,entry_ema_slow_slope_points_sign |
| entry_momentum_quality | PRE_ENTRY_KNOWN | momentum_quality_bucket | OK | entry_momentum_bucket | entry_momentum_quality_bucket |
| entry_momentum_slope_last3 | PRE_ENTRY_KNOWN | momentum_slope_bucket | OK | entry_momentum_slope_last3 | entry_momentum_slope_last3_bucket,entry_momentum_slope_last3_sign |
| entry_momentum_delta_last3 | PRE_ENTRY_KNOWN | momentum_slope_bucket | OK | entry_momentum_delta_last3 | entry_momentum_delta_last3_bucket,entry_momentum_delta_last3_sign |
| entry_adverse_recent_velocity | PRE_ENTRY_KNOWN | velocity_bucket | OK | entry_adverse_recent_velocity | entry_adverse_recent_velocity_abs_bucket,entry_adverse_recent_velocity_sign |
| entry_adverse_points_recent_high | PRE_ENTRY_KNOWN | adverse_points_bucket | OK | entry_adverse_points_recent_high | entry_adverse_points_recent_high_bucket |
| entry_adverse_points_session_high | PRE_ENTRY_KNOWN | adverse_points_bucket | OK | entry_adverse_points_session_high | entry_adverse_points_session_high_bucket |
| prior_exit_reason_1 | PRE_ENTRY_KNOWN | categorical | OK | prior_exit_reason_1 | prior_exit_reason_1 |
| prior_exit_reason_2 | PRE_ENTRY_KNOWN | categorical | OK | prior_exit_reason_2 | prior_exit_reason_2 |
| prior_exit_reason_3 | PRE_ENTRY_KNOWN | categorical | OK | prior_exit_reason_3 | prior_exit_reason_3 |
| prior_tp2 | PRE_ENTRY_KNOWN | bool | OK | prior_tp2 | prior_tp2 |
| prior_cts_h | PRE_ENTRY_KNOWN | bool | OK | prior_cts_h | prior_cts_h |
| prior_bsl | PRE_ENTRY_KNOWN | bool | OK | prior_bsl | prior_bsl |
| max_adverse_velocity_5s | POST_ENTRY_PATH_DIAGNOSTIC | velocity_bucket | OK | max_adverse_velocity_5s | max_adverse_velocity_5s_abs_bucket,max_adverse_velocity_5s_sign |
| max_adverse_velocity_10s | POST_ENTRY_PATH_DIAGNOSTIC | velocity_bucket | OK | max_adverse_velocity_10s | max_adverse_velocity_10s_abs_bucket,max_adverse_velocity_10s_sign |
| adverse_velocity_0_10 | POST_ENTRY_PATH_DIAGNOSTIC | velocity_bucket | OK | adverse_velocity_0_10 | adverse_velocity_0_10_abs_bucket,adverse_velocity_0_10_sign |
| adverse_velocity_0_15 | POST_ENTRY_PATH_DIAGNOSTIC | velocity_bucket | OK | adverse_velocity_0_15 | adverse_velocity_0_15_abs_bucket,adverse_velocity_0_15_sign |
| first_mae_ge_3_time_sec | POST_ENTRY_PATH_DIAGNOSTIC | touch_time_bucket | OK | first_mae_ge_3_time_sec | first_mae_ge_3_time_sec_bucket |
| first_mae_ge_4_time_sec | POST_ENTRY_PATH_DIAGNOSTIC | touch_time_bucket | OK | first_mae_ge_4_time_sec | first_mae_ge_4_time_sec_bucket |
| first_mae_ge_5_time_sec | POST_ENTRY_PATH_DIAGNOSTIC | touch_time_bucket | OK | first_mae_ge_5_time_sec | first_mae_ge_5_time_sec_bucket |
| first_mae_ge_7_time_sec | POST_ENTRY_PATH_DIAGNOSTIC | touch_time_bucket | OK | first_mae_ge_7_time_sec | first_mae_ge_7_time_sec_bucket |
| first_mfe_ge_1_time_sec | POST_ENTRY_PATH_DIAGNOSTIC | touch_time_bucket | OK | first_mfe_ge_1_time_sec | first_mfe_ge_1_time_sec_bucket |
| first_mfe_ge_1_5_time_sec | POST_ENTRY_PATH_DIAGNOSTIC | touch_time_bucket | OK | first_mfe_ge_1_5_time_sec | first_mfe_ge_1_5_time_sec_bucket |
| first_mfe_ge_2_time_sec | POST_ENTRY_PATH_DIAGNOSTIC | touch_time_bucket | OK | first_mfe_ge_2_time_sec | first_mfe_ge_2_time_sec_bucket |
| max_recovery_after_mae_ge_4 | POST_ENTRY_PATH_DIAGNOSTIC | recovery_points_bucket | OK | max_recovery_after_mae_ge_4 | max_recovery_after_mae_ge_4_bucket |
| max_recovery_after_mae_ge_5 | POST_ENTRY_PATH_DIAGNOSTIC | recovery_points_bucket | OK | max_recovery_after_mae_ge_5 | max_recovery_after_mae_ge_5_bucket |
| recovered_to_breakeven_after_mae_ge_4 | POST_ENTRY_PATH_DIAGNOSTIC | bool | OK | recovered_to_breakeven_after_mae_ge_4 | recovered_to_breakeven_after_mae_ge_4 |
| recovered_to_tp1_after_mae_ge_4 | POST_ENTRY_PATH_DIAGNOSTIC | bool | OK | recovered_to_tp1_after_mae_ge_4 | recovered_to_tp1_after_mae_ge_4 |
| had_mfe_ge_1_5_before_mae_ge_3 | POST_ENTRY_PATH_DIAGNOSTIC | bool | OK | had_mfe_ge_1_5_before_mae_ge_3 | had_mfe_ge_1_5_before_mae_ge_3 |
| had_mfe_ge_2_before_mae_ge_4 | POST_ENTRY_PATH_DIAGNOSTIC | bool | OK | had_mfe_ge_2_before_mae_ge_4 | had_mfe_ge_2_before_mae_ge_4 |


## Missing / unresolved columns

_none_


## Reading guide

- `negative_rate_pct` is P(BSL | BSL∪CTS1 and condition) by default.
- `positive_rate_pct` is P(CTS1 | BSL∪CTS1 and condition) by default.
- `PRE_ENTRY_KNOWN` rows are candidates for entry rules, size-down rules, or block rules.
- `POST_ENTRY_PATH_DIAGNOSTIC` rows validate the physical state after entry; they are not deployable entry predictors.
- Build final rules from materiality: contrast_trades, negative/positive_n, session_count, capture_pct, and rate_pct, not lift alone.
