#!/usr/bin/env python3
"""
Fetch Ohio Nurse Aide records by "Search by Registry Number" flow.

For each row in all-failing-records-consolidated.csv (or any input CSV):
  - Take RegistryNumber
  - Strip non-digits
  - If len < 12, left-pad with zeros to 12 digits
  - Go to Nurse Aide Registry website
  - Enter this value into the "Registry Number" field
  - Click Search
  - Click Continue on popup
  - Scrape details using the same parsing logic as ohio_scraper_200_all_new_v2.py
  - Write one row to the output CSV with columns:

    FirstLetter,RegistryNumber,Name,LastKnownEmployer,EmployerCounty,
    OriginalApprovalDate,Expires,EligibleToWork,RegistryStatus
"""

import argparse
import csv
import sys
from typing import Optional, Dict, List

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException

# your existing scraper module
import ohio_scraper_200_all_new_v2 as base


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


def open_search_page(driver) -> WebDriverWait:
    """
    Use the existing BASE_URL and WAIT_TIME to open the public search page.
    We reuse base.open_search_page so it waits until the form is ready.
    """
    wait = WebDriverWait(driver, base.WAIT_TIME)
    base.open_search_page(driver, wait)
    return wait


def search_by_registry_number(driver, wait: WebDriverWait, reg12: str) -> bool:
    """
    On the public Nurse Aide search page:

      - Enter reg12 into the "Registry Number" field
      - Click the Search button
      - Click Continue on popup if it appears
      - Handle the global alert if it appears
      - Wait until either a details section appears or we time out

    Returns True if we believe details loaded, False on failure / timeout.
    """

    # Clear any existing search fields
    for field_id in ["RegistryNumber", "FirstName", "LastName"]:
        try:
            el = driver.find_element(By.ID, field_id)
            el.clear()
        except Exception:
            pass

    # Locate the "Registry Number" input:
    # 1) try by ID
    # 2) fallback: by label "Registry Number"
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
        print("ERROR: could not locate Registry Number input.", file=sys.stderr)
        return False

    reg_input.clear()
    reg_input.send_keys(reg12)

    # Click the main Search button (same ID as in your scraper: btPublicNurseAideSearch)
    try:
        search_btn = wait.until(
            EC.element_to_be_clickable((By.ID, "btPublicNurseAideSearch"))
        )
        search_btn.click()
    except TimeoutException:
        print(f"ERROR: Search button not clickable for {reg12}", file=sys.stderr)
        return False

    # Click "Continue" on popup if present
    try:
        cont_btn = WebDriverWait(driver, 5).until(
            EC.element_to_be_clickable((By.ID, "btnContinue"))
        )
        cont_btn.click()
    except TimeoutException:
        # no popup, that's fine
        pass

    # Handle any "global alert" overlay using your existing helper
    try:
        base.handle_global_alert(driver, timeout=2)
    except Exception:
        pass

    # Now wait for a "details" container to show.
    # These selectors are the same targets your open_and_extract_details_by_reg uses:
    details_selector = (
        "#publicNurseAide, fieldset#publicNurseAide, "
        "#nurseAideDetails, .nurse-aide-details"
    )

    try:
        WebDriverWait(driver, base.WAIT_TIME).until(
            EC.presence_of_element_located(
                (By.CSS_SELECTOR, details_selector)
            )
        )
        return True
    except TimeoutException:
        print(
            f"[WARN] Timeout waiting for details after search by registry {reg12}",
            file=sys.stderr,
        )
        return False


def fetch_details_for_registry(
    driver,
    reg12: str,
    first_letter: str,
    name_hint: str,
) -> Optional[Dict[str, str]]:
    """
    Full flow for one registry number:

      - Open search page
      - Search by registry number
      - If details appear: parse them using base.parse_details_page
      - Map to CSV columns using base.details_to_row

    Returns dict keyed by base.CSV_COLUMNS or None if not found/failed.
    """

    wait = WebDriverWait(driver, base.WAIT_TIME)
    base.open_search_page(driver, wait)

    if not search_by_registry_number(driver, wait, reg12):
        return None

    # Now we *should* be on the details view already.
    # Use your robust parser to read the fields.
    try:
        details = base.parse_details_page(driver)
    except Exception as e:
        print(f"[WARN] parse_details_page failed for {reg12}: {e}", file=sys.stderr)
        return None

    # Name in grid is usually the canonical one, but we don't have the grid here.
    # We'll pass name_hint from the input file; base.details_to_row will still work.
    row_list: List[str] = base.details_to_row(
        first_letter or "",
        reg12,
        name_hint or "",
        details,
    )

    if len(row_list) != len(base.CSV_COLUMNS):
        print(
            f"[WARN] Unexpected row length for {reg12}. "
            f"Expected {len(base.CSV_COLUMNS)}, got {len(row_list)}; skipping.",
            file=sys.stderr,
        )
        return None

    return {col: val for col, val in zip(base.CSV_COLUMNS, row_list)}


def main():
    parser = argparse.ArgumentParser(
        description="Fetch Ohio Nurse Aide records by 'Search by Registry Number' using ohio_scraper_200_all_new_v2 logic."
    )
    parser.add_argument(
        "input_csv",
        help="Input CSV path (must contain a 'RegistryNumber' column).",
    )
    parser.add_argument(
        "-o",
        "--output",
        help="Output CSV path (default: input name + '_regsearch.csv')",
        default=None,
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional limit for number of rows to process (for testing).",
    )
    args = parser.parse_args()

    in_path = args.input_csv
    out_path = args.output or in_path.replace(".csv", "") + "_regsearch.csv"

    with open(in_path, newline="", encoding="utf-8") as fin:
        reader = csv.DictReader(fin)
        in_fields = reader.fieldnames or []

        if "RegistryNumber" not in in_fields:
            print("ERROR: input CSV must have a 'RegistryNumber' column.", file=sys.stderr)
            sys.exit(1)

        # Output columns: same as your main scraper
        out_fields = list(base.CSV_COLUMNS)

        with open(out_path, "w", newline="", encoding="utf-8") as fout:
            writer = csv.DictWriter(fout, fieldnames=out_fields)
            writer.writeheader()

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

                    # FirstLetter: use existing if present, otherwise derive from Name
                    first_letter = (row.get("FirstLetter") or "").strip()
                    name_hint = (row.get("Name") or "").strip()

                    if not first_letter:
                        if name_hint:
                            first_letter = name_hint[:2].upper()
                        else:
                            first_letter = "??"

                    print(f"[{idx}] Fetching reg {reg12} (from {raw_reg!r})...")

                    rec = fetch_details_for_registry(
                        driver=driver,
                        reg12=reg12,
                        first_letter=first_letter,
                        name_hint=name_hint,
                    )

                    if rec is None:
                        print(
                            f"[{idx}]  -> FAILED to fetch data for {reg12}",
                            file=sys.stderr,
                        )
                        continue

                    writer.writerow(rec)
                    success_count += 1

            finally:
                try:
                    base.hard_stop_driver(driver)
                except Exception:
                    pass

    print(f"\nDone. Successfully wrote {success_count} records to: {out_path}")


if __name__ == "__main__":
    main()
