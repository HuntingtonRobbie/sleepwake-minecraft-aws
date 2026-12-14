#!/usr/bin/env python3
"""Summarize wake-time trials: p50 and p95 per condition, plus every raw run.

Usage: python3 analyze.py results/*.csv  (or the listener's wakes.csv)

Percentiles use linear interpolation between order statistics (same as numpy's
default), so with 10 runs p95 lies between the two slowest runs.
"""

import csv
import sys
from collections import defaultdict

COLUMNS = [
    ("total_t4_t0", "Total (T4-T0)"),
    ("d_t1_t0", "T1-T0 start call"),
    ("d_t2_t1", "T2-T1 to running"),
    ("d_t4_t2", "T4-T2 Minecraft boot"),
    ("d_t3_t2", "T3-T2 status checks"),
]


def percentile(values, p):
    xs = sorted(values)
    if not xs:
        return float("nan")
    k = (len(xs) - 1) * p / 100
    lo = int(k)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def main(paths):
    groups = defaultdict(list)
    for path in paths:
        with open(path, newline="") as fh:
            for row in csv.DictReader(fh):
                if row.get("result", "ok") != "ok":
                    continue
                groups[row.get("label") or row.get("trigger") or path].append(row)

    for label, rows in groups.items():
        print(f"\n## {label}  (n = {len(rows)})\n")
        print("| Stage | p50 (s) | p95 (s) | min | max |")
        print("| --- | --- | --- | --- | --- |")
        for col, name in COLUMNS:
            vals = [float(r[col]) for r in rows if r.get(col)]
            if vals:
                print(f"| {name} | {percentile(vals, 50):.1f} | {percentile(vals, 95):.1f} "
                      f"| {min(vals):.1f} | {max(vals):.1f} |")
        print("\nRaw runs (total seconds):",
              ", ".join(f"{float(r['total_t4_t0']):.1f}" for r in rows if r.get("total_t4_t0")))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    main(sys.argv[1:])
