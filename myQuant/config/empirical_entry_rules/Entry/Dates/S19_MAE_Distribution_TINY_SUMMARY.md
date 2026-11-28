# S19 MAE Distribution — tiny summary

Rows used: 11720 / 11884 complete (98.62%).

## MAE bands
- 0-1: n=3299, avg=2.7819, PF=123.8596, win=93.82%, TP2=50.92%, CTS1-H=0.0%, BSL=0.0%, deep=0.0%.
- 1-2: n=2118, avg=1.4812, PF=7.1824, win=70.59%, TP2=28.85%, CTS1-H=0.0%, BSL=0.0%, deep=0.0%.
- 2-3: n=1649, avg=0.5013, PF=1.7676, win=50.58%, TP2=19.47%, CTS1-H=0.3%, BSL=0.0%, deep=0.3%.
- 3-4: n=1299, avg=-0.5629, PF=0.5519, win=31.25%, TP2=12.47%, CTS1-H=13.32%, BSL=0.0%, deep=13.32%.
- 4-5: n=1043, avg=-1.4364, PF=0.2278, win=17.45%, TP2=7.19%, CTS1-H=26.75%, BSL=0.0%, deep=26.75%.
- 5-6: n=694, avg=-2.2822, PF=0.1197, win=13.26%, TP2=5.62%, CTS1-H=42.8%, BSL=0.0%, deep=42.8%.
- 6-7: n=428, avg=-3.2052, PF=0.0595, win=9.58%, TP2=3.5%, CTS1-H=55.14%, BSL=0.0%, deep=55.14%.
- 7-8: n=341, avg=-4.3075, PF=0.0403, win=6.74%, TP2=3.81%, CTS1-H=65.4%, BSL=0.0%, deep=65.4%.
- 8-10: n=397, avg=-6.0611, PF=0.0182, win=3.02%, TP2=2.52%, CTS1-H=82.12%, BSL=0.0%, deep=82.12%.
- 10-12: n=208, avg=-7.7903, PF=0.0047, win=1.44%, TP2=0.48%, CTS1-H=75.0%, BSL=10.1%, deep=85.1%.
- >=12: n=244, avg=-11.6751, PF=0.0, win=0.0%, TP2=0.0%, CTS1-H=0.0%, BSL=100.0%, deep=100.0%.

Worst deep-loss MAE band: >=12 with deep_loss=100.0%, avg=-11.6751, PF=0.0.
Most recoverable MAE band: 0-1 with recovery=93.82%, TP2=50.92%.
MAE >=7 population: n=1190, weighted deep-loss rate≈81.52%.
Top context risk by deep-loss rate: prior_exit_reason_1=BSL / BSL n=261, deep=24.14%, avg=-0.137, PF=0.9371.
Top context by avg points: prior_exit_reason_1=TSL / TSL n=372, avg=0.3352, PF=1.204, deep=18.55%.
Early MAE <=75s rows across time buckets: n=10856. Use time buckets to separate early failure from late giveback.

Decision use: find the MAE level where TP2/recovery collapses and BSL/CTS1-H/deep-loss rises. Use that break for early-failure exits; use MFE/giveback studies separately for dynamic trailing.
