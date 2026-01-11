#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse
import csv
import os
import re
import sys
import time
from typing import Dict, List, Optional, Set, Tuple

from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from selenium.common.exceptions import TimeoutException, ElementClickInterceptedException

# Reuse only these helpers (no changes to ohio_scraper_200_all_new_v2.py required)
from ohio_scraper_200_all_new_v2 import (
    make_driver,
    open_search_page,
    hard_stop_driver,
    ensure_dir,
    OUT_DIR,
    WAIT_TIME,
)

# ----------------------------
# Shard parsing / range logic
# ----------------------------

SHARD_RE = re.compile(r"^[A-Z][a-z]$")

def validate_shard(s: str) -> str:
    if not SHARD_RE.fullmatch(s or ""):
        raise ValueError(f"Invalid shard '{s}'. Expected format like 'Aa', 'Bb', ... 'Zz'.")
    return s

def shard_key(s: str) -> Tuple[int, int]:
    return (ord(s[0]) - ord("A"), ord(s[1]) - ord("a"))

def all_shards_Aa_to_Zz() -> List[str]:
    shards: List[str] = []
    for first in range(ord("A"), ord("Z") + 1):
        for second in range(ord("a"), ord("z") + 1):
            shards.append(f"{chr(first)}{chr(second)}")
    return shards

def shards_from_arg(arg: Optional[str]) -> List[str]:
    """
    Allowed:
      None / ""  -> Aa-Zz
      "Bb"       -> just Bb
      "Bb-Hj"    -> inclusive range Bb..Hj
      "Bb-Ag"    -> invalid (end before start)
    """
    all_shards = all_shards_Aa_to_Zz()

    if not arg:
        return all_shards

    arg = arg.strip()

    if "-" not in arg:
        return [validate_shard(arg)]

    parts = arg.split("-")
    if len(parts) != 2:
        raise ValueError("Invalid range format. Use 'Bb-Hj' (single dash) or 'Bb'.")

    start = validate_shard(parts[0].strip())
    end = validate_shard(parts[1].strip())

    if shard_key(end) < shard_key(start):
        raise ValueError(f"Invalid range: '{start}-{end}' (end comes before start).")

    start_k = shard_key(start)
    end_k = shard_key(end)
    return [s for s in all_shards if start_k <= shard_key(s) <= end_k]


# ----------------------------
# Resume + output helpers
# ----------------------------

def read_existing_totals(path: str) -> Dict[str, int]:
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return {}

    totals: Dict[str, int] = {}
    with open(path, "r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            shard = (row.get("Shard") or "").strip()
            total_s = (row.get("TotalRecords") or "").strip()
            if not shard:
                continue
            try:
                totals[shard] = int(total_s)
            except Exception:
                continue
    return totals

def ensure_header_if_needed(path: str, append: bool) -> None:
    if not append:
        return
    if (not os.path.exists(path)) or os.path.getsize(path) == 0:
        with open(path, "a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(["Shard", "TotalRecords"])

def append_row(path: str, shard: str, total: int) -> None:
    with open(path, "a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow([shard, total])


# ----------------------------
# Overlay-safe utilities
# ----------------------------

def wait_overlay_gone(driver, timeout: int = 25):
    try:
        WebDriverWait(driver, timeout).until(
            EC.invisibility_of_element_located((By.CSS_SELECTOR, "div.k-overlay"))
        )
    except TimeoutException:
        pass

def safe_click(driver, wait: WebDriverWait, locator, tries: int = 3):
    last_err = None
    for _ in range(tries):
        try:
            wait_overlay_gone(driver, timeout=20)
            el = wait.until(EC.presence_of_element_located(locator))
            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
            el = wait.until(EC.element_to_be_clickable(locator))
            el.click()
            return
        except ElementClickInterceptedException as e:
            last_err = e
            wait_overlay_gone(driver, timeout=15)
            el = driver.find_element(*locator)
            driver.execute_script("arguments[0].click();", el)
            return
        except Exception as e:
            last_err = e
            time.sleep(0.25)
    raise last_err


# ----------------------------
# Inputs + submit search (FIRST NAME shard only)
# ----------------------------

def find_visible_enabled_by_id(wait: WebDriverWait, driver, element_id: str):
    try:
        el = wait.until(EC.presence_of_element_located((By.ID, element_id)))
        if el.is_displayed() and el.is_enabled():
            return el
    except Exception:
        return None
    return None

def find_first_name_input(driver, wait: WebDriverWait):
    """
    Finds the visible/enabled FIRST NAME input.
    Add your real ID here if it differs.
    """
    candidates = [
        "txtPublicNurseAideFirstName",
        "txtFirstName",
        "FirstName",
        "PublicNurseAideFirstName",
    ]
    for cid in candidates:
        el = find_visible_enabled_by_id(wait, driver, cid)
        if el is not None:
            return el, cid

    # Fallback: first visible enabled text input (best-effort)
    inputs = driver.find_elements(By.CSS_SELECTOR, "input[type='text']")
    for el in inputs:
        try:
            if el.is_displayed() and el.is_enabled():
                return el, el.get_attribute("id") or "<no-id>"
        except Exception:
            continue

    raise RuntimeError(
        "Could not find a usable FIRST NAME input.\n"
        "Open DevTools Console and run:\n"
        "  document.querySelectorAll('input').forEach(i=>console.log(i.id,i.name,i.placeholder))\n"
        "Then add the correct First Name input ID to candidates in find_first_name_input()."
    )

def clear_if_present(driver, wait: WebDriverWait, ids: List[str]):
    for _id in ids:
        el = find_visible_enabled_by_id(wait, driver, _id)
        if el is None:
            continue
        try:
            el.clear()
        except Exception:
            driver.execute_script("arguments[0].value='';", el)

def submit_search_local_firstname_only(driver, wait: WebDriverWait, shard: str):
    """
    Shard applies ONLY to First Name.
    Ensures Last Name is empty if such a field exists.
    """
    wait_overlay_gone(driver, timeout=30)

    # Clear other fields that might constrain results
    clear_if_present(driver, wait, [
        "txtPublicNurseAideLastName", "txtLastName", "LastName", "PublicNurseAideLastName"
    ])
    clear_if_present(driver, wait, [
        "txtPublicNurseAideRegistryNumber", "txtRegistryNumber", "RegistryNumber"
    ])

    # Fill FIRST name prefix with shard
    first_el, used_id = find_first_name_input(driver, wait)
    try:
        first_el.clear()
    except Exception:
        driver.execute_script("arguments[0].value='';", first_el)
    first_el.send_keys(shard)

    # Click Search safely (button ID from your trace)
    safe_click(driver, wait, (By.ID, "btPublicNurseAideSearch"), tries=3)
    wait_overlay_gone(driver, timeout=30)


# ----------------------------
# Pager read (robust)
# ----------------------------

PAGER_SELECTORS = [
    "div.k-pager-info",
    "span.k-pager-info",
    "div.k-grid-pager .k-pager-info",
    "div.k-pager-wrap .k-pager-info",
]

PAGER_TOTAL_RE = re.compile(r"of\s+([\d,]+)\s+items", re.IGNORECASE)

def get_pager_text(driver) -> str:
    for sel in PAGER_SELECTORS:
        els = driver.find_elements(By.CSS_SELECTOR, sel)
        for el in els:
            try:
                if el.is_displayed():
                    txt = (el.text or "").strip()
                    if txt:
                        return txt
            except Exception:
                continue
    return ""

def parse_total_from_pager_text(txt: str) -> Optional[int]:
    if not txt:
        return None
    if "No items" in txt or "no items" in txt:
        return 0
    m = PAGER_TOTAL_RE.search(txt)
    if not m:
        return None
    return int(m.group(1).replace(",", ""))

def wait_for_pager_update(driver, previous_text: str, timeout: int = 35) -> str:
    def _ok(drv):
        txt = get_pager_text(drv)
        if not txt or txt == previous_text:
            return False
        if "No items" in txt or PAGER_TOTAL_RE.search(txt):
            return True
        return False

    WebDriverWait(driver, timeout).until(_ok)
    return get_pager_text(driver)

def read_total_from_pager_local(driver, timeout: int = 35, previous_text: str = "") -> int:
    txt = wait_for_pager_update(driver, previous_text=previous_text, timeout=timeout)
    total = parse_total_from_pager_text(txt)
    if total is None:
        raise TimeoutException(f"Pager text not parseable: '{txt}'")
    return total


# ----------------------------
# Driver creation (headless optional)
# ----------------------------

def make_driver_with_optional_headless(headless: bool):
    if headless:
        try:
            return make_driver(headless=True)
        except TypeError:
            print("[warn] make_driver() does not support headless=True; running non-headless.")
            return make_driver()
    return make_driver()


# ----------------------------
# Counting logic (single driver)
# ----------------------------

def get_total_for_shard(
    driver,
    wait: WebDriverWait,
    shard: str,
    retries: int,
    base_backoff: float,
    pager_timeout: int,
) -> int:
    last_pager = get_pager_text(driver)

    for attempt in range(1, retries + 2):
        try:
            submit_search_local_firstname_only(driver, wait, shard)

            tmo = pager_timeout + (attempt - 1) * 15
            total = read_total_from_pager_local(driver, timeout=tmo, previous_text=last_pager)
            return int(total)

        except Exception as e:
            if attempt <= retries:
                sleep_s = base_backoff * (2 ** (attempt - 1))
                print(f"[warn] {shard} failed (attempt {attempt}/{retries+1}): {e}. Backing off {sleep_s:.2f}s then retrying...")
                time.sleep(sleep_s)
                last_pager = get_pager_text(driver) or last_pager
                continue

            print(f"[error] {shard} failed after {retries+1} tries: {e}. Recording 0.")
            return 0

    return 0


# ----------------------------
# Sanity check + rerun
# ----------------------------

def is_suspicious(total: int, min_suspicious: int) -> bool:
    return total == 0 or (0 < total < min_suspicious)

def rerun_suspicious(driver, wait: WebDriverWait, suspicious: List[str], out_path: str, delay: float):
    if not suspicious:
        return
    print("\n[info] Re-running suspicious shards with stronger settings...")
    for shard in suspicious:
        total = get_total_for_shard(driver, wait, shard, retries=2, base_backoff=1.0, pager_timeout=50)
        print(f"[rerun] {shard}: {total} records")
        append_row(out_path, shard, total)
        time.sleep(delay)
    print("[info] Re-run complete. Output may contain duplicate shard rows; keep latest per shard downstream.")


# ----------------------------
# Main
# ----------------------------

def main():
    parser = argparse.ArgumentParser(description="Count Ohio Nurse Aide Registry records by FIRST-NAME shard.")
    parser.add_argument(
        "shard_or_range",
        nargs="?",
        default=None,
        help="Default Aa-Zz. Use 'Bb' for one shard, or 'Bb-Hj' for a range (inclusive).",
    )
    parser.add_argument("--out", default="ohio_shard_totals.csv", help="Output CSV filename.")
    parser.add_argument("--append", action="store_true", default=True, help="Append to output (default: True).")
    parser.add_argument("--no-append", dest="append", action="store_false", help="Overwrite output (disable append).")
    parser.add_argument("--resume", action="store_true", default=True, help="Resume by skipping shards already in CSV (default: True).")
    parser.add_argument("--no-resume", dest="resume", action="store_false", help="Disable resume behavior.")
    parser.add_argument("--retries", type=int, default=1, help="Retries per shard (default: 1).")
    parser.add_argument("--delay", type=float, default=0.35, help="Delay between shards (seconds).")
    parser.add_argument("--backoff", type=float, default=0.6, help="Base backoff seconds (exponential) on retry.")
    parser.add_argument("--pager-timeout", type=int, default=35, help="Pager update timeout seconds.")
    parser.add_argument("--min-suspicious", type=int, default=5, help="Totals below this (and >0) are suspicious.")
    parser.add_argument("--rerun-suspicious", action="store_true", default=True, help="Auto re-run suspicious shards once.")
    parser.add_argument("--no-rerun-suspicious", dest="rerun_suspicious", action="store_false")
    parser.add_argument("--headless", action="store_true", default=False, help="Run browser headless (if supported).")
    args = parser.parse_args()

    try:
        shards = shards_from_arg(args.shard_or_range)
    except ValueError as e:
        print(f"[invalid] {e}")
        sys.exit(2)

    ensure_dir(OUT_DIR)

    if not args.append:
        with open(args.out, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(["Shard", "TotalRecords"])
        existing = {}
    else:
        ensure_header_if_needed(args.out, append=True)
        existing = read_existing_totals(args.out)

    already_done: Set[str] = set(existing.keys()) if args.resume else set()
    todo = [s for s in shards if s not in already_done]

    if args.resume and already_done:
        print(f"[info] Resume enabled: {len(already_done)} shard(s) already in CSV; {len(todo)} remaining.")
    else:
        print(f"[info] Running {len(todo)} shard(s).")

    if not todo:
        print("[info] Nothing to do.")
        return

    d = make_driver_with_optional_headless(args.headless)
    w = WebDriverWait(d, WAIT_TIME)

    suspicious_found: List[str] = []

    try:
        open_search_page(d, w)

        # Prime pager text (may be empty until first search)
        _ = get_pager_text(d)

        for shard in todo:
            total = get_total_for_shard(
                d, w, shard,
                retries=args.retries,
                base_backoff=args.backoff,
                pager_timeout=args.pager_timeout
            )
            print(f"{shard}: {total} records")
            append_row(args.out, shard, total)

            if is_suspicious(total, args.min_suspicious):
                suspicious_found.append(shard)

            time.sleep(args.delay)

        if suspicious_found:
            print("\n[warn] Suspicious shards detected (0 or very low totals):")
            print(", ".join(suspicious_found))

            susp_path = "suspicious_shards.csv"
            with open(susp_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["Shard"])
                for s in suspicious_found:
                    writer.writerow([s])
            print(f"[info] Wrote suspicious shard list to: {susp_path}")

            if args.rerun_suspicious:
                rerun_suspicious(d, w, suspicious_found, args.out, delay=args.delay)
        else:
            print("\n[info] No suspicious shards detected.")

        print(f"\nDone. Output: {args.out}")

    finally:
        hard_stop_driver(d)


if __name__ == "__main__":
    main()
