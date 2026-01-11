#!/usr/bin/env python3
"""
Validate and auto-fix an Ohio Nurse Aide CSV using your existing
ohio_nar_scraper module and the Ohio Nurse Aide Registry website.

Usage:
    python nar_validate_fix.py ohio_all.csv

Outputs:
    ohio_all_fixed.csv
    ohio_all_validation_report.csv
"""

import argparse
import csv
from dataclasses import dataclass, asdict
from datetime import datetime
from typing import Optional, List, Dict, Tuple

import pandas as pd

# ---- IMPORT YOUR SCRAPER HERE ----
# Make sure your existing scraper file is saved as `ohio_nar_scraper.py`
# in the same directory as this script.
import ohio_nar_scraper as nar

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

NAR_SEARCH_URL = "https://nurseaideregistry.odh.ohio.gov/Public/PublicNurseAideSearch"

REQUIRED_COLUMNS = [
    "FirstLetter",
    "RegistryNumber",
    "Name",
    "LastKnownEmployer",
    "EmployerCounty",
    "OriginalApprovalDate",
    "Expires",
    "EligibleToWork",
    "RegistryStatus",
]

ALLOWED_STATUSES = {"IN Good Standing", "NOT IN Good Standing", "Expired *"}
ALLOWED_ELIGIBLE = {"YES", "NO"}  # we normalize to upper-case


# ---------------- Utility helpers ----------------

def parse_date_safe(value: str) -> Optional[datetime]:
    """Try multiple formats; return None if unparseable."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def is_valid_registry_number(reg: str) -> bool:
    """Exactly 12 digits after stripping non-digits."""
    if reg is None:
        return False
    digits = "".join(ch for ch in str(reg) if ch.isdigit())
    return len(digits) == 12


def normalize_eligible(value: str) -> Optional[str]:
    if value is None:
        return None
    v = str(value).strip().upper()
    if v in ALLOWED_ELIGIBLE:
        return v
    return None


def normalize_status(value: str) -> Optional[str]:
    if value is None:
        return None
    v = str(value).strip()
    if v in ALLOWED_STATUSES:
        return v
    return None


def split_name(name: str) -> Tuple[Optional[str], Optional[str]]:
    """
    Heuristic split of 'Name' into (first, last) guess, in case we later
    want to do name-based searching. Not used directly in this version.
    """
    if not name:
        return None, None
    parts = str(name).split()
    if len(parts) < 2:
        return None, None
    first_guess = parts[0]
    last_guess = " ".join(parts[1:])
    return first_guess, last_guess


# ---------------- Validation structures (rubric) ----------------

@dataclass
class RowValidationResult:
    index: int
    registry_number: str
    has_missing_required: bool
    invalid_date_format: bool
    invalid_status: bool
    invalid_eligible: bool
    approval_after_expiry: bool
    status_vs_eligible_mismatch_1: bool  # IN Good Standing but EligibleToWork != YES
    status_vs_eligible_mismatch_2: bool  # EligibleToWork YES but Status != IN Good Standing
    duplicate_registry_number: bool

    def any_issue(self) -> bool:
        return any([
            self.has_missing_required,
            self.invalid_date_format,
            self.invalid_status,
            self.invalid_eligible,
            self.approval_after_expiry,
            self.status_vs_eligible_mismatch_1,
            self.status_vs_eligible_mismatch_2,
            self.duplicate_registry_number,
        ])


@dataclass
class DatasetScore:
    data_structure_score: int
    data_integrity_score: int
    logical_consistency_score: int

    @property
    def total(self) -> int:
        return (
            self.data_structure_score
            + self.data_integrity_score
            + self.logical_consistency_score
        )


# ---------------- Registry lookup using YOUR scraper ----------------

def open_search_page(driver):
    """Navigate to the public search page and wait for form to appear."""
    driver.get(NAR_SEARCH_URL)
    wait = WebDriverWait(driver, 15)
    # Wait until at least one recognizable label is present
    wait.until(
        EC.presence_of_element_located(
            (By.XPATH, "//label[contains(.,'Registry Number') or contains(.,'Last Name')]")
        )
    )


def search_by_registry(driver, registry_number: str):
    """
    Fill the Registry Number field and submit search.
    Assumes driver is already on the search page.
    """
    wait = WebDriverWait(driver, 15)

    # Find the Registry Number input via its label
    reg_input = wait.until(
        EC.presence_of_element_located(
            (By.XPATH, "//label[contains(.,'Registry Number')]/following::input[1]")
        )
    )
    reg_input.clear()
    reg_input.send_keys(registry_number)

    # Click the Search button
    search_button = wait.until(
        EC.element_to_be_clickable(
            (By.XPATH, "//button[contains(.,'Search')]")
        )
    )
    search_button.click()

    # Wait for at least one row to appear in the results grid
    wait.until(
        EC.presence_of_element_located(
            (By.CSS_SELECTOR, "tr.k-master-row")
        )
    )


def fetch_row_from_registry(
    driver,
    prefix: str,
    registry_number: str,
    name_hint: str,
) -> Optional[Dict[str, str]]:
    """
    Use your ohio_nar_scraper's parsing logic to fetch a single row.

    Strategy:
      1. Open search page
      2. Search by Registry Number
      3. Use nar.click_details_for_reg to open details
      4. Use nar.parse_details_page to parse HTML -> dict
      5. Use nar.details_to_row to get canonical row in your CSV schema
    """
    if not is_valid_registry_number(registry_number):
        return None

    try:
        open_search_page(driver)
        search_by_registry(driver, registry_number)

        # Click details icon for this registry number using your JS helper
        if not nar.click_details_for_reg(driver, registry_number):
            return None

        # Wait briefly for the details panel
        WebDriverWait(driver, 15).until(
            EC.presence_of_element_located(
                (By.CSS_SELECTOR, "#nurseAideDetails, fieldset#publicNurseAide, #publicNurseAide")
            )
        )

        # Parse the details page using your robust parser
        details = nar.parse_details_page(driver)

        # Map parsed dict -> CSV row using your helper
        row_list = nar.details_to_row(prefix, registry_number, name_hint, details)

        if len(row_list) != len(REQUIRED_COLUMNS):
            # Unexpected shape; bail out
            return None

        # Convert list into dict keyed by REQUIRED_COLUMNS
        return {col: val for col, val in zip(REQUIRED_COLUMNS, row_list)}

    except Exception as e:
        print(f"[WARN] fetch_row_from_registry failed for {registry_number}: {e}")
        return None


# ---------------- Validation logic (rubric implementation) ----------------

def validate_dataset(df: pd.DataFrame) -> Tuple[List[RowValidationResult], DatasetScore]:
    results: List[RowValidationResult] = []

    # ----- Data Structure (20 pts) -----
    missing_columns = [c for c in REQUIRED_COLUMNS if c not in df.columns]
    data_structure_score = 0
    if not missing_columns:
        data_structure_score += 10  # Required Columns Present

    empty_required = []
    for c in REQUIRED_COLUMNS:
        if c in df.columns:
            series = df[c].astype(str)
            if series.str.strip().eq("").all():
                empty_required.append(c)
    if not empty_required:
        data_structure_score += 10  # No Empty Columns

    # Precompute duplicates
    reg_counts = df["RegistryNumber"].fillna("").astype(str).value_counts()
    duplicate_regs = {reg for reg, cnt in reg_counts.items() if reg and cnt > 1}

    for idx, row in df.iterrows():
        reg = str(row.get("RegistryNumber", "") or "")
        has_missing_required = any(
            (row.get(col, "") is None) or (str(row.get(col, "")).strip() == "")
            for col in REQUIRED_COLUMNS
        )

        # Date parsing
        approval_raw = row.get("OriginalApprovalDate", "")
        expires_raw = row.get("Expires", "")
        approval_dt = parse_date_safe(approval_raw)
        expires_dt = parse_date_safe(expires_raw)

        invalid_date_format = False
        if approval_raw and approval_dt is None:
            invalid_date_format = True
        if expires_raw and expires_dt is None:
            invalid_date_format = True

        approval_after_expiry = False
        if approval_dt and expires_dt and approval_dt > expires_dt:
            approval_after_expiry = True

        status_raw = row.get("RegistryStatus", "")
        elig_raw = row.get("EligibleToWork", "")

        status_norm = normalize_status(status_raw)
        elig_norm = normalize_eligible(elig_raw)

        invalid_status = bool(status_raw and status_norm is None)
        invalid_eligible = bool(elig_raw and elig_norm is None)

        status_vs_eligible_mismatch_1 = (
            status_norm == "IN Good Standing" and elig_norm == "NO"
        )
        status_vs_eligible_mismatch_2 = (
            elig_norm == "YES" and status_norm != "IN Good Standing"
        )

        duplicate_registry_number = reg in duplicate_regs

        results.append(
            RowValidationResult(
                index=idx,
                registry_number=reg,
                has_missing_required=has_missing_required,
                invalid_date_format=invalid_date_format,
                invalid_status=invalid_status,
                invalid_eligible=invalid_eligible,
                approval_after_expiry=approval_after_expiry,
                status_vs_eligible_mismatch_1=status_vs_eligible_mismatch_1,
                status_vs_eligible_mismatch_2=status_vs_eligible_mismatch_2,
                duplicate_registry_number=duplicate_registry_number,
            )
        )

    # ----- Rubric scoring -----

    # Data Integrity (25 pts)
    data_integrity_score = 0

    # Valid Date Formats (5 pts)
    if not any(r.invalid_date_format for r in results):
        data_integrity_score += 5

    # Unique Registry Numbers (10 pts)
    if not any(r.duplicate_registry_number for r in results):
        data_integrity_score += 10

    # Valid Date Order (5 pts)
    if not any(r.approval_after_expiry for r in results):
        data_integrity_score += 5

    # Valid Statuses (5 pts)
    if not any(r.invalid_status for r in results):
        data_integrity_score += 5

    # Logical Consistency (25 pts)
    logical_consistency_score = 0

    # EligibleToWork Values (5 pts)
    if not any(r.invalid_eligible for r in results):
        logical_consistency_score += 5

    # Good Standing & Eligibility Match (5 pts)
    if not any(r.status_vs_eligible_mismatch_1 for r in results):
        logical_consistency_score += 5

    # EligibleToWork YES => IN Good Standing (10 pts)
    if not any(r.status_vs_eligible_mismatch_2 for r in results):
        logical_consistency_score += 10

    # Approval Before Expiration (5 pts)
    if not any(r.approval_after_expiry for r in results):
        logical_consistency_score += 5

    score = DatasetScore(
        data_structure_score=data_structure_score,
        data_integrity_score=data_integrity_score,
        logical_consistency_score=logical_consistency_score,
    )
    return results, score


# ---------------- Fixing logic ----------------

def fix_row_with_registry(row: pd.Series, driver) -> pd.Series:
    """
    For a given row, use the NAR website (via your scraper's parsing)
    to fill in missing or invalid fields.
    """
    reg = str(row.get("RegistryNumber", "") or "").strip()
    name = str(row.get("Name", "") or "").strip()
    prefix = str(row.get("FirstLetter", "") or "").strip()[:2]

    if not is_valid_registry_number(reg):
        # For now, we only fix rows with a valid-looking registry number.
        # Name-based fixing would require additional grid-click logic.
        return row

    record = fetch_row_from_registry(driver, prefix, reg, name)
    if record is None:
        return row

    # Merge: only overwrite if missing or clearly invalid.
    for col in REQUIRED_COLUMNS:
        old = str(row.get(col, "") or "").strip()
        new = str(record.get(col, "") or "").strip()

        if col in ("OriginalApprovalDate", "Expires"):
            if parse_date_safe(old) is None and parse_date_safe(new):
                row[col] = new
        elif col == "RegistryStatus":
            if normalize_status(old) is None and normalize_status(new):
                row[col] = normalize_status(new)
        elif col == "EligibleToWork":
            if normalize_eligible(old) is None and normalize_eligible(new):
                row[col] = normalize_eligible(new)
        else:
            if not old and new:
                row[col] = new

    return row


def main():
    parser = argparse.ArgumentParser(
        description="Validate and auto-fix an Ohio Nurse Aide CSV using ohio_nar_scraper."
    )
    parser.add_argument("input_csv", help="Path to input CSV")
    parser.add_argument(
        "--limit-fixes",
        type=int,
        default=None,
        help="Limit number of rows to auto-fix (for testing/dev).",
    )
    args = parser.parse_args()

    input_csv = args.input_csv
    output_csv = input_csv.replace(".csv", "") + "_fixed.csv"
    report_csv = input_csv.replace(".csv", "") + "_validation_report.csv"

    df = pd.read_csv(input_csv, dtype=str)

    # Ensure all required columns exist
    for col in REQUIRED_COLUMNS:
        if col not in df.columns:
            df[col] = ""

    # Initial validation
    v1, score1 = validate_dataset(df)
    print(f"Initial score: {score1.total}/70")
    print(
        f"  Data Structure: {score1.data_structure_score}/20, "
        f"Data Integrity: {score1.data_integrity_score}/25, "
        f"Logical Consistency: {score1.logical_consistency_score}/25"
    )

    # Start browser with your scraper's driver factory
    driver = nar.make_driver()

    try:
        problematic = [r for r in v1 if r.any_issue()]
        if args.limit_fixes is not None:
            problematic = problematic[: args.limit_fixes]

        print(f"Attempting to auto-fix {len(problematic)} rows via registry lookups...")

        for r in problematic:
            idx = r.index
            df.loc[idx] = fix_row_with_registry(df.loc[idx], driver)

        # Re-validate after fixes
        v2, score2 = validate_dataset(df)
        print(f"Final score: {score2.total}/70")
        print(
            f"  Data Structure: {score2.data_structure_score}/20, "
            f"Data Integrity: {score2.data_integrity_score}/25, "
            f"Logical Consistency: {score2.logical_consistency_score}/25"
        )

        # Save fixed CSV
        df.to_csv(output_csv, index=False)
        print(f"Fixed CSV written to: {output_csv}")

        # Save validation report (after fixes)
        with open(report_csv, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=list(asdict(v2[0]).keys()) + ["any_issue"],
            )
            writer.writeheader()
            for vr in v2:
                row_dict = asdict(vr)
                row_dict["any_issue"] = vr.any_issue()
                writer.writerow(row_dict)

        print(f"Validation report written to: {report_csv}")

    finally:
        try:
            driver.quit()
        except Exception:
            pass


if __name__ == "__main__":
    main()
