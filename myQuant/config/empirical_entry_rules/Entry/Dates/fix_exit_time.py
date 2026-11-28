#!/usr/bin/env python3
r"""
fix_exit_time.py
================
Repairs the corrupt `exit_time` column in a Slice Explorer positions CSV by
RECONSTRUCTING it from clean fields rather than parsing the broken strings:

        exit_time  :=  entry_time + duration_sec

Why: `entry_time` is uniformly clean naive-IST; `exit_time` is corrupt in two
ways at once (part valid-but-UTC, part an unparseable second format). The
reconstruction bypasses the broken strings entirely and yields one uniform
naive-IST column for every row.

Trust is verified, not assumed. For the subset whose original `exit_time` DOES
parse, the script converts it UTC->IST (+5:30) to get the true exit instant and
checks that `entry_time + duration_sec` lands on it within tolerance. The file
is rewritten ONLY if that match rate clears --min-match; otherwise it refuses
and reports (so a bad `duration_sec` can't be silently propagated).

Output: a corrected positions CSV with
    exit_time       -> reconstructed naive-IST (ISO, seconds)
    exit_time_raw   -> the original (corrupt) value, preserved for audit
Feed the corrected file to PositionExcursionEnricher_RAW_PRICE.py and re-run.

USAGE (Windows / PowerShell):
    python fix_exit_time.py --positions slice_explorer_positions.csv
    python fix_exit_time.py --positions in.csv --out in_TZFIX.csv --min-match 0.95
DEPENDENCY: pandas.
"""

import argparse
import sys
import pandas as pd
import numpy as np

ENTRY_COL = "entry_time"
EXIT_COL  = "exit_time"
DUR_CANDIDATES = ["duration_sec", "xa_duration_sec"]   # tried in order, best wins
IST = "Asia/Kolkata"

def hard_stop(m): print("\n[HARD STOP] " + m, file=sys.stderr); sys.exit(2)
def f2(x): return "n/a" if x is None or (isinstance(x, float) and np.isnan(x)) else ("%.2f" % x)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--positions", required=True)
    ap.add_argument("--out", default=None, help="default: <stem>_TZFIX.csv beside input")
    ap.add_argument("--tolerance-sec", type=float, default=5.0,
                    help="max |reconstructed - parseable-true| to count as a match")
    ap.add_argument("--min-match", type=float, default=0.95,
                    help="min fraction of the parseable subset that must match to rewrite")
    a = ap.parse_args()

    import os
    if not os.path.isfile(a.positions):
        hard_stop("positions file not found: %s" % a.positions)
    df = pd.read_csv(a.positions, low_memory=False)
    for c in (ENTRY_COL, EXIT_COL):
        if c not in df.columns:
            hard_stop("required column missing: %s" % c)
    dur_cols = [c for c in DUR_CANDIDATES if c in df.columns]
    if not dur_cols:
        hard_stop("no duration column found; tried: %s" % ", ".join(DUR_CANDIDATES))

    n = len(df)
    entry = pd.to_datetime(df[ENTRY_COL], errors="coerce")          # clean naive IST
    if entry.isna().any():
        print("WARNING: %d entry_time values unparseable; those rows cannot be repaired."
              % int(entry.isna().sum()))

    # True exit for the parseable subset: original is UTC -> convert to IST, drop tz.
    exit_utc = pd.to_datetime(df[EXIT_COL], errors="coerce", utc=True)
    exit_true_ist = exit_utc.dt.tz_convert(IST).dt.tz_localize(None)
    parseable = exit_true_ist.notna() & entry.notna()
    print("Rows: %d | original exit parseable (subset used for validation): %d"
          % (n, int(parseable.sum())))

    # Validate each duration candidate against that subset; pick the best.
    print("\nValidation of reconstruction (entry + duration) vs parseable true exit:")
    best = None
    for dc in dur_cols:
        dur = pd.to_numeric(df[dc], errors="coerce")
        recon = entry + pd.to_timedelta(dur, unit="s")
        diff = (recon - exit_true_ist).dt.total_seconds().abs()
        sub = parseable & dur.notna()
        if int(sub.sum()) == 0:
            print("  %-16s no overlap with parseable subset -- cannot validate." % dc)
            continue
        match = float((diff[sub] <= a.tolerance_sec).mean())
        med = float(np.nanmedian(diff[sub]))
        neg = int((dur <= 0).sum()); nan = int(dur.isna().sum())
        print("  %-16s match=%.4f within %ss | median|diff|=%ss | dur<=0:%d nan:%d"
              % (dc, match, f2(a.tolerance_sec), f2(round(med, 2)), neg, nan))
        if best is None or match > best["match"]:
            best = {"col": dc, "match": match, "dur": dur, "recon": recon, "median": med}

    if best is None:
        hard_stop("could not validate any duration column against the parseable subset.")

    print("\nBest duration field: %s (match %.4f)." % (best["col"], best["match"]))
    if best["match"] < a.min_match:
        print("\n[REFUSING TO REWRITE] match %.4f < --min-match %.2f. `%s` does not reliably "
              "reproduce the parseable exits, so reconstruction is unsafe. The exit_time "
              "second format must be parsed directly instead -- send me the format-B samples."
              % (best["match"], a.min_match, best["col"]))
        sys.exit(3)

    # Reconstruct for ALL rows. Rows with bad entry/duration stay NaT (flagged).
    recon = best["recon"]
    bad = recon.isna()
    if int(bad.sum()):
        print("NOTE: %d rows have unusable entry/duration and get a blank exit_time "
              "(the enricher will mark these incomplete)." % int(bad.sum()))

    out_df = df.copy()
    out_df["exit_time_raw"] = df[EXIT_COL]
    out_df[EXIT_COL] = recon.dt.strftime("%Y-%m-%d %H:%M:%S")   # uniform naive IST

    out_path = a.out or (os.path.splitext(a.positions)[0] + "_TZFIX.csv")
    out_df.to_csv(out_path, index=False)
    print("\nWrote corrected positions -> %s" % out_path)
    print("  exit_time is now reconstructed naive-IST for %d rows; original kept as exit_time_raw."
          % int((~bad).sum()))
    print("  Next: run PositionExcursionEnricher_RAW_PRICE.py --positions \"%s\"" % out_path)

if __name__ == "__main__":
    main()
