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

Columns used:
  - RegistryNumber
  - OriginalApprovalDate  (expected MM/DD/YYYY)

Rules:
1) If RegistryNumber starts with "000" => leading-zero exception:
     - No date logic
     - Sorted first
     - Sorted by numeric registry only
2) Otherwise => date logic:
     - registry last 4 digits (digits-only) = MMYY
     - must match approval date MMYY, where approval is MM/DD/YYYY
         expected MMYY = MM + last two digits of YYYY
     - if mismatch or parse fails => INVALID_DATE:
         - log to ohio_all_error.log
         - sort AFTER "000..." group and BEFORE valid-date records
     - valid-date records sort by (year, month, numeric registry)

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

INPUT_PREFIX = "ohio_"
OUTPUT_PREFIX = "ohio_sorted_"
MERGED_OUTPUT = "ohio_sorted_ALL.csv"
ERROR_LOG = "ohio_all_error.log"
SUMMARY_CSV = "ohio_sort_summary.csv"

REGISTRY_COL = "RegistryNumber"
APPROVAL_COL = "OriginalApprovalDate"
PAD_WIDTH = 12

SHARD_PATTERN = re.compile(r"^ohio_([A-Z][a-z])\.csv$")


# ---------------- Logging ----------------

def log_invalid_date(filename: str, registry: str, approval_date: str, reason: str) -> None:
    ts = datetime.now(UTC).isoformat(timespec="seconds")
    with open(ERROR_LOG, "a", encoding="utf-8") as f:
        f.write(
            f"{ts} | INVALID_DATE | file={filename} | "
            f"registry={registry} | approval={approval_date} | reason={reason}\n"
        )


def log_file_issue(filename: str, reason: str) -> None:
    ts = datetime.now(UTC).isoformat(timespec="seconds")
    with open(ERROR_LOG, "a", encoding="utf-8") as f:
        f.write(f"{ts} | INVALID_DATE | file={filename} | reason={reason}\n")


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
    if not reg_digits:
        return None
    if len(reg_digits) < 4:
        return None
    return reg_digits[-4:]


def parse_approval_mm_yy(approval_str: str):
    """
    Parse OriginalApprovalDate expected as MM/DD/YYYY.
    Returns (mm:int, yy:int, year:int) or (None, None, None) if parse fails.
    """
    if approval_str is None:
        return (None, None, None)

    s = str(approval_str).strip()
    if not s:
        return (None, None, None)

    parts = s.split("/")
    if len(parts) != 3:
        return (None, None, None)

    try:
        mm = int(parts[0])
        year = int(parts[2])
    except ValueError:
        return (None, None, None)

    if not (1 <= mm <= 12) or year < 0:
        return (None, None, None)

    yy = year % 100
    return (mm, yy, year)


# ---------------- Core Sort Logic (returns stats) ----------------

def apply_sort_logic(df: pd.DataFrame, filename: str):
    """
    Returns:
      (sorted_df, stats_dict)
    """
    if REGISTRY_COL not in df.columns:
        raise ValueError(f"Missing required column '{REGISTRY_COL}'")

    has_approval = (APPROVAL_COL in df.columns)
    if not has_approval:
        log_file_issue(filename, f"MISSING_COLUMN {APPROVAL_COL}")

    # Raw series
    reg_raw = df[REGISTRY_COL].fillna("").astype(str).str.strip()

    # group: 0 = startswith "000" (no date logic), 1 = date logic
    df["_group"] = (~reg_raw.str.startswith("000")).astype(int)

    # numeric registry for tie-break + output padding
    reg_digits = reg_raw.apply(digits_only)
    df["_reg_num"] = pd.to_numeric(reg_digits, errors="coerce")

    # date_valid: 0 invalid, 1 valid match (only meaningful in group=1)
    df["_date_valid"] = 0
    df["_sort_year"] = pd.NA
    df["_sort_month"] = pd.NA

    # stats counters
    rows_total = len(df)
    group_000 = int((df["_group"] == 0).sum())
    date_logic_rows = int((df["_group"] == 1).sum())
    invalid_date_rows = 0
    valid_date_rows = 0
    approval_missing_or_unparseable = 0
    registry_too_short = 0
    mmyy_mismatch = 0

    # Validate only date-logic rows
    mask = df["_group"] == 1
    idxs = df.index[mask].tolist()

    for idx in idxs:
        reg = reg_raw.iloc[idx]
        reg_d = reg_digits.iloc[idx]
        appr = df.at[idx, APPROVAL_COL] if has_approval else ""

        last4 = registry_last4_mmyy(reg_d)
        if last4 is None:
            registry_too_short += 1
            invalid_date_rows += 1
            log_invalid_date(filename, reg, appr, "REGISTRY_TOO_SHORT_FOR_MMYY")
            continue

        mm, yy, year = parse_approval_mm_yy(appr)
        if mm is None or yy is None or year is None:
            approval_missing_or_unparseable += 1
            invalid_date_rows += 1
            log_invalid_date(filename, reg, appr, "APPROVAL_DATE_PARSE_FAIL")
            continue

        expected = f"{mm:02d}{yy:02d}"
        if last4 != expected:
            mmyy_mismatch += 1
            invalid_date_rows += 1
            log_invalid_date(filename, reg, appr, f"MMYY_MISMATCH expected={expected} got={last4}")
            continue

        # Valid date match: use approval date year/month as sort keys
        valid_date_rows += 1
        df.at[idx, "_date_valid"] = 1
        df.at[idx, "_sort_year"] = year
        df.at[idx, "_sort_month"] = mm

    # Sort order:
    # 1) group (000-first)
    # 2) invalid-date (0) before valid-date (1)
    # 3) approval year/month for valid-date rows
    # 4) registry number numeric tie-break
    df = df.sort_values(
        by=["_group", "_date_valid", "_sort_year", "_sort_month", "_reg_num"],
        ascending=[True, True, True, True, True],
        na_position="last",
        kind="mergesort",
    )

    # Output formatting: registry padded to 12 digits text
    df[REGISTRY_COL] = df["_reg_num"].apply(pad12_from_numeric)

    # Drop helper columns
    out_df = df.drop(columns=["_group", "_date_valid", "_sort_year", "_sort_month", "_reg_num"])

    stats = {
        "file": filename,
        "rows_total": rows_total,
        "group_000": group_000,
        "date_logic_rows": date_logic_rows,
        "invalid_date_rows": invalid_date_rows,
        "valid_date_rows": valid_date_rows,
        "approval_missing_or_unparseable": approval_missing_or_unparseable,
        "registry_too_short_for_mmyy": registry_too_short,
        "mmyy_mismatch": mmyy_mismatch,
        "missing_approval_column": 0 if has_approval else 1,
    }
    return out_df, stats


# ---------------- Shard Processing ----------------

def sort_one_file(in_path: str, out_path: str):
    filename = os.path.basename(in_path)

    if file_is_effectively_empty(in_path):
        print(f"[SKIP] {filename} is empty")
        return None, None

    try:
        df = pd.read_csv(in_path, dtype={REGISTRY_COL: str, APPROVAL_COL: str}, low_memory=False)
    except EmptyDataError:
        print(f"[SKIP] {filename} unreadable (EmptyDataError)")
        return None, None

    if REGISTRY_COL not in df.columns:
        print(f"[SKIP] {filename} missing '{REGISTRY_COL}'")
        log_file_issue(filename, f"MISSING_COLUMN {REGISTRY_COL}")
        return None, None

    df_sorted, stats = apply_sort_logic(df, filename)
    df_sorted.to_csv(out_path, index=False)
    return df_sorted, stats


# ---------------- Summary Output ----------------

def write_summary_csv(stats_rows):
    if not stats_rows:
        return
    fieldnames = list(stats_rows[0].keys())
    with open(SUMMARY_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(stats_rows)


def print_summary_table(stats_rows, merged_stats=None):
    if not stats_rows:
        return

    # Console-friendly fixed-width table
    cols = [
        ("file", 14),
        ("rows_total", 10),
        ("group_000", 9),
        ("date_logic_rows", 14),
        ("invalid_date_rows", 16),
        ("valid_date_rows", 14),
        ("approval_missing_or_unparseable", 28),
        ("registry_too_short_for_mmyy", 27),
        ("mmyy_mismatch", 13),
    ]

    def fmt(val, width):
        s = str(val)
        return s[:width].ljust(width)

    print("\n===== SUMMARY REPORT (per shard) =====")
    header = "  ".join(fmt(name, width) for name, width in cols)
    print(header)
    print("-" * len(header))

    # totals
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
    print(f"\nSummary CSV written to: {SUMMARY_CSV}")
    print(f"Error log written to:   {ERROR_LOG}")


# ---------------- Main ----------------

def main():
    shard_files = sorted(glob.glob(f"{INPUT_PREFIX}[A-Z][a-z].csv"))

    sorted_dfs = []
    stats_rows = []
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

        df_sorted, stats = sort_one_file(path, out_path)
        if df_sorted is None:
            skipped += 1
            continue

        processed += 1
        sorted_dfs.append(df_sorted)
        stats_rows.append(stats)
        print(f"[OK] {base} → {out_path} | rows={stats['rows_total']} "
              f"| 000={stats['group_000']} | invalid={stats['invalid_date_rows']} | valid={stats['valid_date_rows']}")

    if not sorted_dfs:
        print("[ERROR] No valid shards to merge.")
        return

    print("\n[INFO] Merging all sorted shards...")
    merged = pd.concat(sorted_dfs, ignore_index=True)

    print("[INFO] Applying global sort to merged data...")
    merged_sorted, merged_stats = apply_sort_logic(merged, "MERGED")
    merged_sorted.to_csv(MERGED_OUTPUT, index=False)
    print(f"[OK] Merged output written to {MERGED_OUTPUT}")

    # Summary outputs
    write_summary_csv(stats_rows)
    print_summary_table(stats_rows, merged_stats=merged_stats)

    print(f"\nDone. Processed={processed}, Skipped={skipped}, Total merged rows={len(merged_sorted)}")


if __name__ == "__main__":
    main()
