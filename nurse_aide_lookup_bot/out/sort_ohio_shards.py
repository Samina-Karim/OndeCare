#!/usr/bin/env python3
"""
sort_ohio_shards.py

INPUT:
  ohio_Aa.csv ... ohio_Zz.csv (current directory)

OUTPUT:
  ohio_sorted_Aa.csv ... ohio_sorted_Zz.csv
  ohio_sorted_ALL.csv
  ohio_all_error.log
  ohio_sort_summary.csv
  ohio_sort_yearly_summary.csv

UPDATED INTERPRETATION (based on observed Ohio NAR patterns):
- RegistryNumber trailing MMYY often reflects processing/batch timing, not strict OriginalApprovalDate timing.
- MMYY mismatches are NOT automatically invalid. Many are legitimate (month-end lag, reinstatement/reactivation, etc.).

Rules:
1) If RegistryNumber starts with "000" => leading-zero exception:
     - No date logic
     - Sorted first
     - Sorted by numeric registry only

2) Otherwise => date logic:
     - registry last 4 digits (digits-only) = MMYY (must be 4 digits)
     - approval date parsed as MM/DD/YYYY
     - expected MMYY = MM + last two digits of YYYY

   Classification:
   A) EXACT_MATCH:
       registry MMYY == expected MMYY
   B) LAG_MATCH:
       registry MMYY == (expected MMYY + 1 month) AND approval day >= LAG_DAY_CUTOFF
   C) NONFATAL_MISMATCH:
       any other mismatch, treated as NOT invalid, but logged for analysis

   True FATAL invalid (affects sorting bucket):
     - registry too short for MMYY
     - approval parse fails

Sorting order:
  1) group (000-first)
  2) fatal-invalid rows BEFORE non-fatal/valid rows
  3) then sort by approval (year, month)
  4) then registry numeric tie-break

RegistryNumber output formatting:
  - Always written as 12-digit zero-padded TEXT
"""

import os
import glob
import re
import csv
import pandas as pd
from pandas.errors import EmptyDataError
from datetime import datetime, UTC
from collections import defaultdict

INPUT_PREFIX = "ohio_"
OUTPUT_PREFIX = "ohio_sorted_"
MERGED_OUTPUT = "ohio_sorted_ALL.csv"
ERROR_LOG = "ohio_all_error.log"
SUMMARY_CSV = "ohio_sort_summary.csv"
YEARLY_CSV = "ohio_sort_yearly_summary.csv"

REGISTRY_COL = "RegistryNumber"
APPROVAL_COL = "OriginalApprovalDate"
PAD_WIDTH = 12

SHARD_PATTERN = re.compile(r"^ohio_([A-Z][a-z])\.csv$")

# Month-end lag cutoff: approvals on/after this day may legitimately have registry MMYY = next month.
LAG_DAY_CUTOFF = 25


# ---------------- Logging ----------------

def log_date_flag(filename: str, registry: str, approval_date: str, reason: str) -> None:
    ts = datetime.now(UTC).isoformat(timespec="seconds")
    with open(ERROR_LOG, "a", encoding="utf-8") as f:
        f.write(
            f"{ts} | DATE_FLAG | file={filename} | "
            f"registry={registry} | approval={approval_date} | reason={reason}\n"
        )


def log_file_issue(filename: str, reason: str) -> None:
    ts = datetime.now(UTC).isoformat(timespec="seconds")
    with open(ERROR_LOG, "a", encoding="utf-8") as f:
        f.write(f"{ts} | FILE_FLAG | file={filename} | reason={reason}\n")


# ---------------- Helpers ----------------

def file_is_effectively_empty(path: str) -> bool:
    try:
        if os.path.getsize(path) == 0:
            return True
        with open(path, "rb") as f:
            chunk = f.read(4096)
        return chunk.strip() == b""
    except OSError:
        return True


def digits_only(s: str) -> str:
    return "".join(ch for ch in str(s) if ch.isdigit())


def pad12_from_numeric(n) -> str:
    try:
        if pd.isna(n):
            return ""
        i = int(n)
        if i < 0:
            return ""
        return str(i).zfill(PAD_WIDTH)
    except Exception:
        return ""


def registry_last4_mmyy(reg_digits: str):
    if not reg_digits or len(reg_digits) < 4:
        return None
    return reg_digits[-4:]


def parse_approval_mm_dd_yyyy(approval_str: str):
    """
    Parse OriginalApprovalDate expected as MM/DD/YYYY.
    Returns (mm:int, dd:int, yy:int, year:int) or (None, None, None, None) if parse fails.
    """
    if approval_str is None:
        return (None, None, None, None)

    s = str(approval_str).strip()
    if not s:
        return (None, None, None, None)

    parts = s.split("/")
    if len(parts) != 3:
        return (None, None, None, None)

    try:
        mm = int(parts[0])
        dd = int(parts[1])
        year = int(parts[2])
    except ValueError:
        return (None, None, None, None)

    if not (1 <= mm <= 12) or not (1 <= dd <= 31) or year < 0:
        return (None, None, None, None)

    yy = year % 100
    return (mm, dd, yy, year)


def add_one_month(mm: int, yy: int):
    mm2 = mm + 1
    yy2 = yy
    if mm2 == 13:
        mm2 = 1
        yy2 = (yy + 1) % 100
    return mm2, yy2


# ---------------- Core Sort Logic ----------------

def apply_sort_logic(df: pd.DataFrame, filename: str):
    """
    Returns:
      (sorted_df, stats_dict, yearly_rows_list)

    yearly_rows_list contains dicts:
      {file, approval_year, exact_match, lag_match, nonfatal_mismatch, fatal_invalid}

    NOTE: fatal_invalid usually has no parseable year; so fatal_invalid in yearly rows is typically 0.
    """
    if REGISTRY_COL not in df.columns:
        raise ValueError(f"Missing required column '{REGISTRY_COL}'")

    has_approval = (APPROVAL_COL in df.columns)
    if not has_approval:
        log_file_issue(filename, f"MISSING_COLUMN {APPROVAL_COL}")

    reg_raw = df[REGISTRY_COL].fillna("").astype(str).str.strip()

    # group: 0 = startswith "000" (no date logic), 1 = date logic
    df["_group"] = (~reg_raw.str.startswith("000")).astype(int)

    reg_digits = reg_raw.apply(digits_only)
    df["_reg_num"] = pd.to_numeric(reg_digits, errors="coerce")

    # fatal invalid affects sorting bucket
    df["_fatal_invalid"] = 0

    # Sort keys
    df["_sort_year"] = pd.NA
    df["_sort_month"] = pd.NA

    # stats
    rows_total = len(df)
    group_000 = int((df["_group"] == 0).sum())
    date_logic_rows = int((df["_group"] == 1).sum())

    fatal_invalid_rows = 0
    approval_missing_or_unparseable = 0
    registry_too_short = 0

    exact_match = 0
    lag_match = 0
    nonfatal_mismatch = 0

    # Yearly buckets by approval year
    yearly = defaultdict(lambda: {"exact_match": 0, "lag_match": 0, "nonfatal_mismatch": 0, "fatal_invalid": 0})

    # Process date-logic rows
    mask = df["_group"] == 1
    idxs = df.index[mask].tolist()

    for idx in idxs:
        reg = reg_raw.iloc[idx]
        reg_d = reg_digits.iloc[idx]
        appr = df.at[idx, APPROVAL_COL] if has_approval else ""

        last4 = registry_last4_mmyy(reg_d)
        if last4 is None:
            registry_too_short += 1
            fatal_invalid_rows += 1
            df.at[idx, "_fatal_invalid"] = 1
            log_date_flag(filename, reg, appr, "FATAL:REGISTRY_TOO_SHORT_FOR_MMYY")
            continue

        mm, dd, yy, year = parse_approval_mm_dd_yyyy(appr)
        if mm is None or dd is None or yy is None or year is None:
            approval_missing_or_unparseable += 1
            fatal_invalid_rows += 1
            df.at[idx, "_fatal_invalid"] = 1
            log_date_flag(filename, reg, appr, "FATAL:APPROVAL_DATE_PARSE_FAIL")
            continue

        yb = yearly[year]

        expected = f"{mm:02d}{yy:02d}"
        df.at[idx, "_sort_year"] = year
        df.at[idx, "_sort_month"] = mm

        if last4 == expected:
            exact_match += 1
            yb["exact_match"] += 1
            continue

        mm2, yy2 = add_one_month(mm, yy)
        expected_plus1 = f"{mm2:02d}{yy2:02d}"

        if dd >= LAG_DAY_CUTOFF and last4 == expected_plus1:
            lag_match += 1
            yb["lag_match"] += 1
            continue

        nonfatal_mismatch += 1
        yb["nonfatal_mismatch"] += 1
        log_date_flag(filename, reg, appr, f"NONFATAL:MMYY_MISMATCH expected={expected} got={last4}")

    # Sort
    df = df.sort_values(
        by=["_group", "_fatal_invalid", "_sort_year", "_sort_month", "_reg_num"],
        ascending=[True, True, True, True, True],
        na_position="last",
        kind="mergesort",
    )

    # Output formatting
    df[REGISTRY_COL] = df["_reg_num"].apply(pad12_from_numeric)

    out_df = df.drop(columns=["_group", "_fatal_invalid", "_sort_year", "_sort_month", "_reg_num"])

    stats = {
        "file": filename,
        "rows_total": rows_total,
        "group_000": group_000,
        "date_logic_rows": date_logic_rows,
        "fatal_invalid_rows": fatal_invalid_rows,
        "approval_missing_or_unparseable": approval_missing_or_unparseable,
        "registry_too_short_for_mmyy": registry_too_short,
        "exact_match": exact_match,
        "lag_match": lag_match,
        "nonfatal_mismatch": nonfatal_mismatch,
        "missing_approval_column": 0 if has_approval else 1,
        "lag_day_cutoff": LAG_DAY_CUTOFF,
    }

    yearly_rows = []
    for yr in sorted(yearly.keys()):
        yearly_rows.append({
            "file": filename,
            "approval_year": yr,
            "exact_match": yearly[yr]["exact_match"],
            "lag_match": yearly[yr]["lag_match"],
            "nonfatal_mismatch": yearly[yr]["nonfatal_mismatch"],
            "fatal_invalid": yearly[yr]["fatal_invalid"],
        })

    return out_df, stats, yearly_rows


# ---------------- Shard Processing ----------------

def sort_one_file(in_path: str, out_path: str):
    filename = os.path.basename(in_path)

    if file_is_effectively_empty(in_path):
        print(f"[SKIP] {filename} is empty")
        return None, None, None

    try:
        df = pd.read_csv(in_path, dtype={REGISTRY_COL: str, APPROVAL_COL: str}, low_memory=False)
    except EmptyDataError:
        print(f"[SKIP] {filename} unreadable (EmptyDataError)")
        return None, None, None

    if REGISTRY_COL not in df.columns:
        print(f"[SKIP] {filename} missing '{REGISTRY_COL}'")
        log_file_issue(filename, f"MISSING_COLUMN {REGISTRY_COL}")
        return None, None, None

    df_sorted, stats, yearly_rows = apply_sort_logic(df, filename)
    df_sorted.to_csv(out_path, index=False)
    return df_sorted, stats, yearly_rows


# ---------------- Summary Output ----------------

def write_summary_csv(stats_rows):
    if not stats_rows:
        return
    fieldnames = list(stats_rows[0].keys())
    with open(SUMMARY_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(stats_rows)


def compute_all_shards_yearly(yearly_rows):
    agg = defaultdict(lambda: {"exact_match": 0, "lag_match": 0, "nonfatal_mismatch": 0, "fatal_invalid": 0})
    for r in yearly_rows:
        if r.get("file") == "ALL_SHARDS":
            continue
        yr = int(r["approval_year"])
        agg[yr]["exact_match"] += int(r["exact_match"])
        agg[yr]["lag_match"] += int(r["lag_match"])
        agg[yr]["nonfatal_mismatch"] += int(r["nonfatal_mismatch"])
        agg[yr]["fatal_invalid"] += int(r["fatal_invalid"])
    return agg


def write_yearly_summary_csv(yearly_rows):
    """
    Writes per-file per-year counts and an ALL_SHARDS rollup.
    Returns the ALL_SHARDS aggregate dict.
    """
    if not yearly_rows:
        return {}

    agg = compute_all_shards_yearly(yearly_rows)

    all_rows = []
    for yr in sorted(agg.keys()):
        all_rows.append({
            "file": "ALL_SHARDS",
            "approval_year": yr,
            "exact_match": agg[yr]["exact_match"],
            "lag_match": agg[yr]["lag_match"],
            "nonfatal_mismatch": agg[yr]["nonfatal_mismatch"],
            "fatal_invalid": agg[yr]["fatal_invalid"],
        })

    out = yearly_rows + all_rows
    fieldnames = ["file", "approval_year", "exact_match", "lag_match", "nonfatal_mismatch", "fatal_invalid"]

    with open(YEARLY_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(out)

    return agg


def print_yearly_lag_table(all_shards_agg):
    """
    Prints a compact yearly rollup showing lag_rate over time.
    lag_rate = lag_match / (exact_match + lag_match + nonfatal_mismatch)
    """
    if not all_shards_agg:
        return

    cols = [
        ("year", 6),
        ("exact", 10),
        ("lag", 10),
        ("mismatch", 12),
        ("total", 10),
        ("lag_rate", 10),
    ]

    def fmt(s, w):
        s = str(s)
        return s[:w].ljust(w)

    print("\n===== YEARLY LAG REPORT (ALL_SHARDS) =====")
    header = "  ".join(fmt(name, width) for name, width in cols)
    print(header)
    print("-" * len(header))

    for yr in sorted(all_shards_agg.keys()):
        exact = all_shards_agg[yr]["exact_match"]
        lag = all_shards_agg[yr]["lag_match"]
        mismatch = all_shards_agg[yr]["nonfatal_mismatch"]
        total = exact + lag + mismatch
        lag_rate = (lag / total) if total else 0.0

        line = "  ".join([
            fmt(yr, 6),
            fmt(exact, 10),
            fmt(lag, 10),
            fmt(mismatch, 12),
            fmt(total, 10),
            fmt(f"{lag_rate:.4f}", 10),
        ])
        print(line)

    print("-" * len(header))
    print(f"Lag cutoff day used: {LAG_DAY_CUTOFF}\n")


def print_summary_table(stats_rows, merged_stats=None):
    if not stats_rows:
        return

    cols = [
        ("file", 14),
        ("rows_total", 10),
        ("group_000", 9),
        ("date_logic_rows", 14),
        ("fatal_invalid_rows", 17),
        ("exact_match", 11),
        ("lag_match", 9),
        ("nonfatal_mismatch", 16),
    ]

    def fmt(val, width):
        s = str(val)
        return s[:width].ljust(width)

    print("\n===== SUMMARY REPORT (per shard) =====")
    header = "  ".join(fmt(name, width) for name, width in cols)
    print(header)
    print("-" * len(header))

    totals = {k: 0 for k, _ in cols if k != "file"}

    for r in stats_rows:
        line = "  ".join(fmt(r.get(name, ""), width) for name, width in cols)
        print(line)
        for k in totals:
            totals[k] += int(r.get(k, 0))

    print("-" * len(header))
    total_line = "  ".join(
        fmt("TOTAL", cols[0][1]) if name == "file" else fmt(totals.get(name, 0), width)
        for name, width in cols
    )
    print(total_line)

    if merged_stats:
        print("\n===== MERGED FILE SUMMARY =====")
        for k, v in merged_stats.items():
            if k == "file":
                continue
            print(f"{k}: {v}")

    print(f"\nSummary CSV written to:      {SUMMARY_CSV}")
    print(f"Yearly summary written to:   {YEARLY_CSV}")
    print(f"Error log written to:        {ERROR_LOG}")
    print(f"Lag cutoff day:              {LAG_DAY_CUTOFF}")


# ---------------- Main ----------------

def main():
    shard_files = sorted(glob.glob(f"{INPUT_PREFIX}[A-Z][a-z].csv"))

    sorted_dfs = []
    stats_rows = []
    yearly_rows_all = []
    processed = 0
    skipped = 0

    for path in shard_files:
        base = os.path.basename(path)
        m = SHARD_PATTERN.match(base)
        if not m:
            skipped += 1
            continue

        shard = m.group(1)
        out_path = f"{OUTPUT_PREFIX}{shard}.csv"

        df_sorted, stats, yearly_rows = sort_one_file(path, out_path)
        if df_sorted is None:
            skipped += 1
            continue

        processed += 1
        sorted_dfs.append(df_sorted)
        stats_rows.append(stats)
        yearly_rows_all.extend(yearly_rows or [])

        print(
            f"[OK] {base} → {out_path} | rows={stats['rows_total']} "
            f"| 000={stats['group_000']} | fatal_invalid={stats['fatal_invalid_rows']} "
            f"| exact={stats['exact_match']} | lag={stats['lag_match']} | nonfatal_mismatch={stats['nonfatal_mismatch']}"
        )

    if not sorted_dfs:
        print("[ERROR] No valid shards to merge.")
        return

    print("\n[INFO] Merging all sorted shards...")
    merged = pd.concat(sorted_dfs, ignore_index=True)

    print("[INFO] Applying global sort to merged data...")
    merged_sorted, merged_stats, merged_yearly_rows = apply_sort_logic(merged, "MERGED")
    merged_sorted.to_csv(MERGED_OUTPUT, index=False)
    print(f"[OK] Merged output written to {MERGED_OUTPUT}")

    # Add merged yearly rows too (so you can inspect MERGED vs ALL_SHARDS if you want)
    if merged_yearly_rows:
        yearly_rows_all.extend(merged_yearly_rows)

    # Write summaries
    write_summary_csv(stats_rows)
    all_shards_agg = write_yearly_summary_csv(yearly_rows_all)

    print_summary_table(stats_rows, merged_stats=merged_stats)

    # NEW: console mini-table showing lag_rate by year
    print_yearly_lag_table(all_shards_agg)

    print(f"Done. Processed={processed}, Skipped={skipped}, Total merged rows={len(merged_sorted)}")


if __name__ == "__main__":
    main()
