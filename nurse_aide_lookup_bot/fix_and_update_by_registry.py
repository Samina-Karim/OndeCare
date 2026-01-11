#!/usr/bin/env python3
"""
Workflow:

Default mode (scrape + update + merge):
1) Read a CSV (e.g., all-failing-records-consolidated.csv) containing RegistryNumber.
2) For each row:
   - Strip non-digits from RegistryNumber.
   - If len < 12, left-pad with zeros to 12 digits.
   - On the Ohio Nurse Aide Registry website, use "Search by Registry Number":
       * Enter the 12-digit RegistryNumber.
       * Click Search.
       * Click Continue on popup.
   - Parse the resulting details using logic from ohio_scraper_200_all_new_v2.py.
   - Retry up to 3 times in case of timeouts/errors.
   - Print the scraped record to the console.
3) Store all successfully scraped records (one row per registry).
4) For each scraped record:
   - Use FirstLetter to open out/ohio_{FirstLetter}.csv.
   - Locate the row with the same RegistryNumber.
   - Update that row with the new data.
5) After all updates, run merge_ohio.py.

Update-only mode (--update-only):
1) Read an input CSV that already contains updated records
   (e.g., all-failing-records-consolidated_regsearch.csv).
2) For each row:
   - Normalize RegistryNumber to 12-digit format (same logic).
   - Determine FirstLetter (from column; fallback from Name).
3) Build an updates map and update out/ohio_{FirstLetter}.csv files.
4) Run merge_ohio.py.
"""

import argparse
import csv
import os
import sys
from typing import Optional, Dict, List

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException
import subprocess

# Import your existing scraper module
import ohio_scraper_200_all_new_v2 as base


# ---------------- Registry number normalization ----------------

def normalize_registry_number(raw: str) -> Optional[str]:
    """
    Strip non-digits and, if length < 12, left-pad with zeros to 12 digits.
    Return None if no digits found.
    """
    if raw is None:
        return None
    s = str(raw).strip()
    digits = "".join(ch for ch in s if ch.isdigit())
    if not digits:
        return None
    if len(digits) < 12:
        digits = digits.zfill(12)
    return digits


# ---------------- Site interaction helpers ----------------

def open_search_page(driver) -> WebDriverWait:
    """
    Use BASE_URL and WAIT_TIME to open the public search page.
    Reuses base.open_search_page so it waits until the form is ready.
    """
    wait = WebDriverWait(driver, base.WAIT_TIME)
    base.open_search_page(driver, wait)
    return wait


def search_by_registry_number(driver, wait: WebDriverWait, reg12: str) -> None:
    """
    On the public Nurse Aide search page:

      - Enter reg12 into the "Registry Number" field
      - Click the Search button
      - Click Continue on popup if it appears
      - Handle global alert if it appears
      - Wait until a details container appears

    Raises TimeoutException if details never load in time.
    """

    # Clear search fields if present
    for field_id in ["RegistryNumber", "FirstName", "LastName"]:
        try:
            el = driver.find_element(By.ID, field_id)
            el.clear()
        except Exception:
            pass

    # Locate Registry Number input
    reg_input = None
    try:
        reg_input = driver.find_element(By.ID, "RegistryNumber")
    except Exception:
        try:
            label = driver.find_element(
                By.XPATH, "//label[contains(.,'Registry Number')]"
            )
            reg_input = label.find_element(By.XPATH, "following::input[1]")
        except Exception:
            reg_input = None

    if reg_input is None:
        raise RuntimeError("Could not locate Registry Number input on page.")

    reg_input.clear()
    reg_input.send_keys(reg12)

    # Click Search button
    search_btn = wait.until(
        EC.element_to_be_clickable((By.ID, "btPublicNurseAideSearch"))
    )
    search_btn.click()

    # Click "Continue" on popup if present
    try:
        cont_btn = WebDriverWait(driver, 5).until(
            EC.element_to_be_clickable((By.ID, "btnContinue"))
        )
        cont_btn.click()
    except TimeoutException:
        # No popup, that's fine
        pass

    # Handle any "global alert" overlay
    try:
        base.handle_global_alert(driver, timeout=2)
    except Exception:
        pass

    # Wait for details container to appear
    details_selector = (
        "#publicNurseAide, fieldset#publicNurseAide, "
        "#nurseAideDetails, .nurse-aide-details"
    )
    WebDriverWait(driver, base.WAIT_TIME).until(
        EC.presence_of_element_located((By.CSS_SELECTOR, details_selector))
    )


def fetch_details_for_registry_once(
    driver,
    reg12: str,
    first_letter: str,
    name_hint: str,
) -> Optional[Dict[str, str]]:
    """
    Single attempt to fetch details for one registry number.

    - Open search page
    - search_by_registry_number(...)
    - parse_details_page(...)
    - map to CSV columns using details_to_row

    Returns dict keyed by base.CSV_COLUMNS, or None on failure.
    """
    wait = WebDriverWait(driver, base.WAIT_TIME)
    base.open_search_page(driver, wait)

    # If search fails with TimeoutException, let it propagate to the caller
    search_by_registry_number(driver, wait, reg12)

    # Now details should be visible; parse using your robust parser
    details = base.parse_details_page(driver)

    row_list: List[str] = base.details_to_row(
        first_letter or "",
        reg12,
        name_hint or "",
        details,
    )

    if len(row_list) != len(base.CSV_COLUMNS):
        print(
            f"  [WARN] Unexpected row length for {reg12}. "
            f"Expected {len(base.CSV_COLUMNS)}, got {len(row_list)}; skipping.",
            file=sys.stderr,
        )
        return None

    return {col: val for col, val in zip(base.CSV_COLUMNS, row_list)}


def fetch_details_for_registry_with_retries(
    driver,
    reg12: str,
    first_letter: str,
    name_hint: str,
    attempts: int = 3,
) -> Optional[Dict[str, str]]:
    """
    Try to fetch details for a registry number, retrying up to `attempts`
    times in case of timeouts or other errors.
    """
    last_err = None
    for k in range(1, attempts + 1):
        try:
            print(f"    Attempt {k}/{attempts} for reg {reg12}...")
            rec = fetch_details_for_registry_once(driver, reg12, first_letter, name_hint)
            if rec is not None:
                return rec
        except TimeoutException as e:
            last_err = e
            print(
                f"    [Timeout] reg {reg12} on attempt {k}/{attempts}: {e}",
                file=sys.stderr,
            )
        except Exception as e:
            last_err = e
            print(
                f"    [Error] reg {reg12} on attempt {k}/{attempts}: {e}",
                file=sys.stderr,
            )

    print(
        f"  [FAIL] Giving up on {reg12} after {attempts} attempts. Last error: {last_err}",
        file=sys.stderr,
    )
    return None


# ---------------- Updating shard CSVs in out/ ----------------

def update_shard_files(
    updates: Dict[str, Dict[str, Dict[str, str]]],
    out_dir: str = "out",
) -> None:
    """
    updates: dict mapping FirstLetter -> ( RegistryNumber -> record_dict )

    For each FirstLetter:
      - open out/ohio_{FirstLetter}.csv
      - locate rows whose RegistryNumber matches keys in updates[FirstLetter]
      - replace the entire row with record_dict for that registry
      - write back the file
    """
    for fl, reg_map in updates.items():
        shard_name = f"ohio_{fl}.csv"
        shard_path = os.path.join(out_dir, shard_name)

        if not os.path.exists(shard_path):
            print(
                f"[WARN] Shard file not found for FirstLetter {fl!r}: {shard_path}",
                file=sys.stderr,
            )
            continue

        print(f"Updating shard {shard_path}...")

        # Read existing rows
        with open(shard_path, newline="", encoding="utf-8") as fin:
            reader = csv.DictReader(fin)
            fieldnames = reader.fieldnames or list(base.CSV_COLUMNS)
            rows = list(reader)

        # Ensure all base columns exist in fieldnames
        for col in base.CSV_COLUMNS:
            if col not in fieldnames:
                fieldnames.append(col)

        # Update matching rows
        updated_count = 0
        for row in rows:
            reg = (row.get("RegistryNumber") or "").strip()
            if reg in reg_map:
                # Overwrite this row with the new record values
                new_rec = reg_map[reg]
                for col in base.CSV_COLUMNS:
                    if col in new_rec:
                        row[col] = new_rec[col]
                updated_count += 1

        # Write back
        with open(shard_path, "w", newline="", encoding="utf-8") as fout:
            writer = csv.DictWriter(fout, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

        print(f"  -> Updated {updated_count} rows in {shard_name}")


def run_merge_ohio():
    """Call merge_ohio.py in the same directory as this script."""
    merge_script = os.path.join(os.path.dirname(__file__), "merge_ohio.py")
    if not os.path.exists(merge_script):
        print(f"[WARN] merge_ohio.py not found at {merge_script}; skipping merge.", file=sys.stderr)
        return

    print("\nRunning merge_ohio.py...")
    try:
        subprocess.run([sys.executable, merge_script], check=True)
        print("merge_ohio.py completed successfully.")
    except subprocess.CalledProcessError as e:
        print(f"[ERROR] merge_ohio.py failed: {e}", file=sys.stderr)


# ---------------- Main workflow ----------------

def main():
    parser = argparse.ArgumentParser(
        description=(
            "Fetch by Registry Number, update shard files in out/, then run merge_ohio.py.\n"
            "Use --update-only to skip scraping and only update shard files based on the input CSV."
        )
    )
    parser.add_argument(
        "input_csv",
        help="Path to CSV. In default mode: failing records. In --update-only: already-scraped records.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional limit on number of rows to process (for testing). Ignored in update-only mode.",
    )
    parser.add_argument(
        "--update-only",
        action="store_true",
        help="Do not scrape; treat input CSV as the source of new data and only update shard files + merge.",
    )
    args = parser.parse_args()

    in_path = args.input_csv

    # This dict will be filled in either mode:
    # updates[firstLetter][registryNumber] = record_dict
    updates: Dict[str, Dict[str, Dict[str, str]]] = {}

    if args.update_only:
        # -----------------------------------
        # UPDATE-ONLY MODE
        # -----------------------------------
        print("Running in UPDATE-ONLY mode (no scraping).")
        with open(in_path, newline="", encoding="utf-8") as fin:
            reader = csv.DictReader(fin)
            in_fields = reader.fieldnames or []

            if "RegistryNumber" not in in_fields:
                print("ERROR: input CSV must have a 'RegistryNumber' column.", file=sys.stderr)
                sys.exit(1)

            for idx, row in enumerate(reader, start=1):
                raw_reg = row.get("RegistryNumber", "") or ""
                reg12 = normalize_registry_number(raw_reg)
                if not reg12:
                    print(
                        f"[{idx}] Skipping row with no digits in RegistryNumber: {raw_reg!r}",
                        file=sys.stderr,
                    )
                    continue

                first_letter = (row.get("FirstLetter") or "").strip()
                name_hint = (row.get("Name") or "").strip()

                if not first_letter:
                    if name_hint:
                        first_letter = name_hint[:2].upper()
                    else:
                        first_letter = "Aa"

                # Build record using base.CSV_COLUMNS, falling back to empty strings if missing
                rec = {col: row.get(col, "") for col in base.CSV_COLUMNS}
                rec["FirstLetter"] = first_letter
                rec["RegistryNumber"] = reg12

                updates.setdefault(first_letter, {})
                updates[first_letter][reg12] = rec

        print(f"\nCollected {sum(len(v) for v in updates.values())} records from input for shard updates.")

    else:
        # -----------------------------------
        # SCRAPE + UPDATE MODE
        # -----------------------------------
        with open(in_path, newline="", encoding="utf-8") as fin:
            reader = csv.DictReader(fin)
            in_fields = reader.fieldnames or []

            if "RegistryNumber" not in in_fields:
                print("ERROR: input CSV must have a 'RegistryNumber' column.", file=sys.stderr)
                sys.exit(1)

            driver = base.make_driver()
            success_count = 0

            try:
                for idx, row in enumerate(reader, start=1):
                    if args.limit is not None and success_count >= args.limit:
                        break

                    raw_reg = row.get("RegistryNumber", "") or ""
                    reg12 = normalize_registry_number(raw_reg)

                    if not reg12:
                        print(
                            f"[{idx}] Skipping row with no digits in RegistryNumber: {raw_reg!r}",
                            file=sys.stderr,
                        )
                        continue

                    # FirstLetter: use original if present, else derive from Name
                    first_letter = (row.get("FirstLetter") or "").strip()
                    name_hint = (row.get("Name") or "").strip()

                    if not first_letter:
                        if name_hint:
                            first_letter = name_hint[:2].upper()
                        else:
                            first_letter = "Aa"  # fall back shard

                    print(f"[{idx}] Fetching reg {reg12} (from {raw_reg!r}), FirstLetter={first_letter!r}...")

                    rec = fetch_details_for_registry_with_retries(
                        driver=driver,
                        reg12=reg12,
                        first_letter=first_letter,
                        name_hint=name_hint,
                        attempts=3,
                    )

                    if rec is None:
                        print(f"[{idx}]  -> FAILED to fetch data for {reg12}", file=sys.stderr)
                        continue

                    # Make sure FirstLetter and RegistryNumber in record match
                    rec["FirstLetter"] = first_letter
                    rec["RegistryNumber"] = reg12

                    # 🔹 Display the scraped data
                    print("    Scraped record:")
                    for col in base.CSV_COLUMNS:
                        print(f"      {col}: {rec.get(col, '')}")

                    updates.setdefault(first_letter, {})
                    updates[first_letter][reg12] = rec
                    success_count += 1

            finally:
                try:
                    base.hard_stop_driver(driver)
                except Exception:
                    pass

        print(f"\nScraping complete. Successfully fetched {success_count} records.")

    if not updates:
        print("No records to update in out/; exiting.")
        return

    # Update shard CSVs in out/
    update_shard_files(updates, out_dir="out")

    # Run merge_ohio.py
    run_merge_ohio()


if __name__ == "__main__":
    main()
