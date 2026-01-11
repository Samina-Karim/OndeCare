#!/usr/bin/env python3
"""
Ohio Nurse Aide Registry - Shard Page Counter (v2 fixed)

Fixes included:
1) Removes DeprecationWarning: datetime.utcnow() -> timezone-aware UTC timestamps.
2) Prevents false zeros when pager isn't ready:
   - Waits for results to be "ready" (Kendo total OR rows OR alert).
   - Reads totals from Kendo Grid datasource (most reliable), then falls back to pager text parse.
   - If pager can't be read AND 0 rows, returns -1 with status "needs_rerun" (instead of 0).

Extras:
- --make-rerun-file <txt> : build rerun list from an existing CSV/Excel output
  (shards where Status in {"needs_rerun","error"} OR Count < 0)

Behavior unchanged otherwise:
- Headless by default
- Handles Continue popup + global alert
- Writes Excel + CSV after every shard
- Ctrl+C saves partial
- --resume to skip done shards
- --speed profiles
- --rerun-file to run only listed shards
- Logs INFO/ERROR to a log file
- NEVER changes Kendo page size
"""

import argparse
import os
import random
import re
import string
import sys
import time
import traceback
from datetime import datetime, timezone
from typing import List, Optional

import pandas as pd
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from selenium.common.exceptions import (
    TimeoutException,
    ElementClickInterceptedException,
    StaleElementReferenceException,
    WebDriverException,
)

URL = "https://nurseaideregistry.odh.ohio.gov/Public/PublicNurseAideSearch"

# ---------------- Speed profiles ----------------
SPEEDS = {
    "fast": {
        "shard_sleep_base": 0.15,
        "shard_sleep_spread": 0.15,
        "click_wait_after": 0.08,
        "overlay_timeout": 4,
        "pager_timeout": 6,
        "search_wait": 12,
    },
    "normal": {
        "shard_sleep_base": 1.0,
        "shard_sleep_spread": 0.6,
        "click_wait_after": 0.25,
        "overlay_timeout": 8,
        "pager_timeout": 12,
        "search_wait": 20,
    },
    "safe": {
        "shard_sleep_base": 1.5,
        "shard_sleep_spread": 0.8,
        "click_wait_after": 0.35,
        "overlay_timeout": 12,
        "pager_timeout": 18,
        "search_wait": 30,
    },
}
CFG = dict(SPEEDS["fast"])  # default; overridden in main()

# ---------------- Logging helpers ----------------
def setup_logging(log_path: str):
    """
    Minimal logger to file + stdout.
    """
    import logging
    logger = logging.getLogger("ohio_shard_counter")
    logger.setLevel(logging.INFO)
    # clear prior handlers
    for h in list(logger.handlers):
        logger.removeHandler(h)

    fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")

    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setLevel(logging.INFO)
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    sh = logging.StreamHandler(sys.stdout)
    sh.setLevel(logging.INFO)
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    return logger

def log_exception(logger, shard: str, exc: Exception):
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    logger.error("Shard %s | %s: %s\n%s", shard, type(exc).__name__, str(exc), tb)

# ---------------- Utilities ----------------

def human_jitter(base: float, spread: float) -> float:
    return max(0.05, base + random.uniform(-spread, spread))

def wait_overlays_clear(driver, timeout=None) -> bool:
    t = CFG["overlay_timeout"] if timeout is None else timeout
    end = time.time() + t
    while time.time() < end:
        try:
            overlays = driver.find_elements(By.CSS_SELECTOR, ".k-overlay, .k-loading-mask, .modal-backdrop")
            if not any(o.is_displayed() for o in overlays):
                return True
        except Exception:
            return True
        time.sleep(0.15)
    return False

def robust_click(driver, elem, wait_after=None):
    wa = CFG["click_wait_after"] if wait_after is None else wait_after
    try:
        elem.click(); time.sleep(wa); return
    except (ElementClickInterceptedException, StaleElementReferenceException):
        pass
    wait_overlays_clear(driver)
    try:
        driver.execute_script("try{arguments[0].scrollIntoView({block:'center'});}catch(e){}", elem)
    except Exception:
        pass
    try:
        ActionChains(driver).move_to_element(elem).pause(0.02).click().perform()
        time.sleep(wa); return
    except Exception:
        pass
    try:
        driver.execute_script("try{arguments[0].click();}catch(e){}", elem)
        time.sleep(wa); return
    except Exception:
        pass

def handle_global_alert(driver, timeout=2) -> Optional[str]:
    deadline = time.time() + max(0, timeout)
    while True:
        try:
            data = driver.execute_script("""
                var w = document.getElementById('globalAlertWindow');
                if (!w) return null;
                var cs = window.getComputedStyle(w);
                var visible = (cs.display !== 'none' && cs.visibility !== 'hidden' && (w.offsetWidth + w.offsetHeight) > 0);
                var txt = (w.innerText || w.textContent || '').trim();
                return [visible, txt];
            """)
        except Exception:
            data = None

        if data and data[0]:
            txt = (data[1] or "")
            try:
                ok = driver.find_element(By.ID, "btnOk")
                robust_click(driver, ok)
            except Exception:
                try:
                    driver.execute_script("try{ GlobalAlertDialogClose('Ok',''); }catch(e){}")
                except Exception:
                    pass
            wait_overlays_clear(driver)
            return "no_records" if "no records" in txt.lower() else "alert_closed"

        if timeout == 0 or time.time() >= deadline:
            return None
        time.sleep(0.1)

def normalize_text(txt: str) -> str:
    if not txt:
        return ""
    txt = txt.replace("\u00A0", " ")   # NBSP -> space
    txt = txt.replace("\u2013", "-")   # en dash -> hyphen
    txt = txt.replace("\u2014", "-")   # em dash -> hyphen
    txt = " ".join(txt.split())        # collapse whitespace
    return txt

def kendo_grid_total(driver) -> Optional[int]:
    """
    Return Kendo Grid datasource total() if available, else None.
    """
    try:
        total = driver.execute_script(r"""
            try {
                if (window.jQuery) {
                    var grids = jQuery(".k-grid");
                    for (var i=0; i<grids.length; i++){
                        var g = jQuery(grids[i]).data("kendoGrid");
                        if (g && g.dataSource) {
                            var tot = g.dataSource.total();
                            if (typeof tot === "number") return tot;
                        }
                    }
                }
            } catch(e) {}
            return null;
        """)
        if isinstance(total, (int, float)) and total >= 0:
            return int(total)
    except Exception:
        pass
    return None

def wait_results_ready(driver, timeout=None) -> bool:
    """
    Wait until either:
      - global alert visible, OR
      - Kendo grid datasource total available, OR
      - >= 1 row rendered
    Prevents reading pager/rows too early (which causes false 0s).
    """
    t = CFG["search_wait"] if timeout is None else timeout
    end = time.time() + t

    while time.time() < end:
        # alert visible?
        try:
            txt = driver.execute_script("""
                var w = document.getElementById('globalAlertWindow');
                if (!w) return null;
                var cs = window.getComputedStyle(w);
                var visible = (cs.display !== 'none' && cs.visibility !== 'hidden' && (w.offsetWidth + w.offsetHeight) > 0);
                if (!visible) return null;
                return (w.innerText || w.textContent || '').trim();
            """)
            if txt:
                return True
        except Exception:
            pass

        # kendo total ready?
        if kendo_grid_total(driver) is not None:
            return True

        # rows rendered?
        try:
            rows = driver.find_elements(By.CSS_SELECTOR, "table tbody tr")
            rows = [r for r in rows if r.is_displayed()]
            if len(rows) > 0:
                return True
        except Exception:
            pass

        time.sleep(0.15)

    return False

def read_total_from_pager(driver, timeout=None) -> Optional[int]:
    """
    Prefer reading Kendo datasource total; fallback to parsing pager text like '1 - 10 of 2,345 items'.
    """
    t = CFG["pager_timeout"] if timeout is None else timeout
    end = time.time() + t

    while time.time() < end:
        # 1) Kendo (best)
        total = kendo_grid_total(driver)
        if total is not None:
            return total

        # 2) Pager text parse (looser regex)
        try:
            pattern = re.compile(r"\bof\s+([\d,]+)\b", re.I)
            selectors = [
                ".k-pager-info.k-label",
                ".k-pager-info",
                ".k-pager-wrap .k-pager-info",
                "span.k-label",
            ]
            elems = driver.find_elements(By.CSS_SELECTOR, ", ".join(selectors))
            for el in elems:
                try:
                    txt = (el.text or "").strip()
                    if not txt:
                        txt = driver.execute_script(
                            "return arguments[0].innerText || arguments[0].textContent || '';", el
                        ) or ""
                        txt = txt.strip()
                    txt = normalize_text(txt)
                    if not txt:
                        continue
                    m = pattern.search(txt)
                    if m:
                        return int(m.group(1).replace(",", ""))
                except Exception:
                    continue
        except Exception:
            pass

        time.sleep(0.1)

    return None

# ---------------- Browser & page helpers ----------------

def build_driver(headful: bool = False) -> webdriver.Chrome:
    opts = Options()
    if not headful:
        opts.add_argument("--headless=new")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--window-size=1280,900")
    opts.add_argument("--disable-extensions")
    opts.add_argument("--incognito")
    opts.add_argument("--blink-settings=imagesEnabled=false")
    try:
        opts.page_load_strategy = "eager"
    except Exception:
        pass
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)

    try:
        from webdriver_manager.chrome import ChromeDriverManager
        driver = webdriver.Chrome(ChromeDriverManager().install(), options=opts)
    except Exception:
        driver = webdriver.Chrome(options=opts)

    driver.set_page_load_timeout(30)
    return driver

def wait_for_any(driver, locators, timeout=None):
    t = CFG["search_wait"] if timeout is None else timeout
    end_time = time.time() + t
    last_exc = None
    while time.time() < end_time:
        for i, (by, sel) in enumerate(locators):
            try:
                el = WebDriverWait(driver, 1.5).until(EC.visibility_of_element_located((by, sel)))
                return el, i
            except Exception as e:
                last_exc = e
        time.sleep(0.1)
    raise TimeoutException(f"Could not find expected element within {t}s. Last error: {last_exc}")

def open_search_page(driver):
    driver.get(URL)
    first_name_locators = [
        (By.CSS_SELECTOR, '#FirstName'),
        (By.CSS_SELECTOR, 'input[name="FirstName"]'),
        (By.XPATH, '//label[contains(.,"First Name")]/following::input[1]'),
        (By.XPATH, '//input[contains(@placeholder, "First Name") or contains(@aria-label,"First Name")]'),
        (By.CSS_SELECTOR, 'input[type="text"]'),
    ]
    el, _ = wait_for_any(driver, first_name_locators)
    return el

def clear_and_type(el, text):
    try:
        el.clear()
    except Exception:
        el.send_keys(Keys.CONTROL, "a")
        el.send_keys(Keys.DELETE)
    el.send_keys(text)

def click_search_and_handle_continue(driver):
    wait_overlays_clear(driver)
    search_locators = [
        (By.ID, "btPublicNurseAideSearch"),
        (By.XPATH, '//button[normalize-space()="Search"]'),
        (By.CSS_SELECTOR, 'button[type="submit"]'),
        (By.XPATH, '//input[@type="submit" and (contains(@value,"Search") or contains(@aria-label,"Search"))]'),
        (By.XPATH, '//button[contains(.,"Search")]'),
    ]
    btn, _ = wait_for_any(driver, search_locators)
    robust_click(driver, btn)

    # Handle "Continue" if present
    try:
        cont = WebDriverWait(driver, 3).until(EC.element_to_be_clickable((By.ID, "btnContinue")))
        robust_click(driver, cont)
    except TimeoutException:
        pass

    # ENTER fallback on FirstName
    try:
        first_name = driver.find_element(By.ID, "FirstName")
        first_name.send_keys(Keys.ENTER)
    except Exception:
        pass

    _ = handle_global_alert(driver, timeout=1)
    wait_overlays_clear(driver)

# ---------------- Shard helpers ----------------

def std_shard(s: str) -> str:
    s = str(s).strip()
    if len(s) == 2 and s.isalpha():
        return s[0].upper() + s[1].lower()
    return s

def shard_range(start: str = "AA", end: str = "ZZ") -> List[str]:
    s = start.strip().upper(); e = end.strip().upper()
    sidx = (ord(s[0])-65)*26 + (ord(s[1])-65)
    eidx = (ord(e[0])-65)*26 + (ord(e[1])-65)
    if sidx > eidx: sidx, eidx = eidx, sidx
    out = []
    for idx in range(sidx, eidx+1):
        a, b = divmod(idx, 26)
        out.append(chr(65+a) + chr(65+b).lower())
    return out

def query_shard(driver, shard: str, logger) -> tuple[int, str]:
    """
    Returns (count, status)
    status in: 'ok', 'no_records', 'pager_fallback_rowcount', 'needs_rerun', 'error'
    """
    try:
        open_search_page(driver)

        if "captcha" in driver.page_source.lower():
            logger.info("Shard %s | CAPTCHA detected. Waiting for user...", shard)
            input("Solve CAPTCHA in the browser, then press ENTER here to continue... ")

        first_name = driver.find_element(By.ID, "FirstName")
        clear_and_type(first_name, shard)
        click_search_and_handle_continue(driver)

        # NEW: wait until results are actually ready (prevents early read -> false 0)
        wait_results_ready(driver)

        got = handle_global_alert(driver, timeout=1)
        if got == "no_records":
            return 0, "no_records"

        wait_overlays_clear(driver)

        total = read_total_from_pager(driver)
        if total is not None:
            return total, "ok"

        # Fallback: visible row count (ONLY if >0; otherwise mark needs_rerun)
        rows = driver.find_elements(By.CSS_SELECTOR, "table tbody tr")
        rows = [r for r in rows if r.is_displayed()]
        if len(rows) > 0:
            logger.info("Shard %s | Pager not parsed. Fallback to visible row count: %d", shard, len(rows))
            return len(rows), "pager_fallback_rowcount"

        logger.info("Shard %s | Pager not parsed and 0 visible rows. Marking as needs_rerun.", shard)
        return -1, "needs_rerun"

    except Exception as e:
        log_exception(logger, shard, e)
        return -1, "error"

# ---------------- Main ----------------

def load_existing(path: str) -> pd.DataFrame:
    if os.path.exists(path):
        try:
            return pd.read_excel(path)
        except Exception:
            pass
    return pd.DataFrame(columns=["Shard", "Count", "Status", "Timestamp"])

def write_outputs(results_df: pd.DataFrame, xlsx_out: str, csv_out: str):
    results_df.sort_values(by=["Shard"], inplace=True, ignore_index=True)
    results_df.to_excel(xlsx_out, index=False)
    results_df.to_csv(csv_out, index=False)

def make_rerun_file_from_outputs(out_xlsx: str, out_csv: str, rerun_path: str, logger) -> int:
    """
    Create a rerun file of shards where:
      - Status in {"needs_rerun","error"} OR
      - Count < 0
    Reads CSV if present, else Excel.
    """
    df = None
    if out_csv and os.path.exists(out_csv):
        try:
            df = pd.read_csv(out_csv)
        except Exception:
            df = None
    if df is None and out_xlsx and os.path.exists(out_xlsx):
        try:
            df = pd.read_excel(out_xlsx)
        except Exception:
            df = None

    if df is None or df.empty:
        logger.info("No existing outputs found to build rerun file.")
        with open(rerun_path, "w", encoding="utf-8") as f:
            f.write("")
        return 0

    # Normalize expected cols
    if "Shard" not in df.columns:
        logger.info("Output file missing 'Shard' column; cannot build rerun file.")
        with open(rerun_path, "w", encoding="utf-8") as f:
            f.write("")
        return 0

    if "Status" not in df.columns:
        df["Status"] = ""

    if "Count" not in df.columns:
        df["Count"] = 0

    bad = df[
        (df["Status"].astype(str).str.lower().isin({"needs_rerun", "error"})) |
        (pd.to_numeric(df["Count"], errors="coerce").fillna(0) < 0)
    ].copy()

    shards = [std_shard(s) for s in bad["Shard"].astype(str).tolist()]
    # de-dupe, keep stable order
    seen = set()
    uniq = []
    for s in shards:
        if s not in seen:
            seen.add(s)
            uniq.append(s)

    with open(rerun_path, "w", encoding="utf-8") as f:
        for s in uniq:
            f.write(s + "\n")

    logger.info("Wrote %d shard(s) to rerun file: %s", len(uniq), rerun_path)
    return len(uniq)

def main():
    global CFG
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="AA", help="Start shard (e.g., AA)")
    parser.add_argument("--end", default="ZZ", help="End shard inclusive (e.g., ZZ)")
    parser.add_argument("--out", default="ohio_shard_counts.xlsx", help="Output Excel file path")
    parser.add_argument("--csv-out", default="ohio_shard_counts.csv", help="Output CSV file path")
    parser.add_argument("--log-file", default="ohio_shard_errors.log", help="Log file (INFO + ERROR)")
    parser.add_argument("--headful", action="store_true", help="Show browser window (non-headless)")
    parser.add_argument("--resume", action="store_true", help="Resume from existing Excel/CSV and skip completed shards")
    parser.add_argument("--speed", choices=["fast","normal","safe"], default="fast",
                        help="Global speed profile (default: fast)")
    parser.add_argument("--rerun-file", help="Path to a text file with one shard per line (e.g., Aa)", default=None)
    parser.add_argument("--rerun-speed", choices=["fast","normal","safe"],
                        help="Speed profile to use when --rerun-file is provided (default: normal)")
    parser.add_argument("--make-rerun-file", default=None,
                        help="Write shards needing rerun to this file, based on existing --out/--csv-out, then exit.")
    args = parser.parse_args()

    logger = setup_logging(args.log_file)
    logger.info("=== Ohio Shard Counter started ===")
    logger.info("Args: %s", vars(args))

    # Base speed profile
    CFG = dict(SPEEDS[args.speed])

    # One-shot: build rerun file from existing outputs and exit
    if args.make_rerun_file:
        make_rerun_file_from_outputs(args.out, args.csv_out, args.make_rerun_file, logger)
        logger.info("=== Ohio Shard Counter finished (rerun file build) ===")
        return

    # Build shard list
    if args.rerun_file:
        with open(args.rerun_file, "r", encoding="utf-8") as f:
            shards = [std_shard(line) for line in f if line.strip()]
        if args.rerun_speed:
            CFG = dict(SPEEDS[args.rerun_speed])
        else:
            CFG = dict(SPEEDS["normal"])
        logger.info("Using rerun file with %d shards. Rerun speed profile: %s", len(shards),
                    args.rerun_speed or "normal")
    else:
        shards = shard_range(args.start, args.end)

    # Load existing results if resuming
    results_df = load_existing(args.out) if args.resume else pd.DataFrame(columns=["Shard", "Count", "Status", "Timestamp"])
    done_set = set(results_df["Shard"].astype(str)) if not results_df.empty else set()

    # Ensure CSV mirrors current results_df if resuming
    if args.resume and os.path.exists(args.csv_out):
        try:
            csv_existing = pd.read_csv(args.csv_out)
            if not csv_existing.empty:
                if set(csv_existing.columns) >= {"Shard","Count"}:
                    results_df = csv_existing
                done_set = set(results_df["Shard"].astype(str))
        except Exception as e:
            logger.warning("Could not read existing CSV (%s): %s", args.csv_out, e)

    driver = build_driver(headful=args.headful)

    try:
        for i, shard in enumerate(shards, 1):
            if args.resume and shard in done_set:
                logger.info("[%d/%d] Shard %s: already done (resume).", i, len(shards), shard)
                continue

            logger.info("[%d/%d] Shard %s: querying...", i, len(shards), shard)
            try:
                count, status = query_shard(driver, shard, logger)
            except TimeoutException as e:
                logger.info("Timeout on %s, retrying quickly...", shard)
                time.sleep(0.6)
                count, status = query_shard(driver, shard, logger)
            except WebDriverException as e:
                log_exception(logger, shard, e)
                count, status = -1, "error"

            # timezone-aware UTC timestamp, Z-suffix
            ts = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

            # Append + save after each shard
            results_df = pd.concat(
                [results_df, pd.DataFrame([{"Shard": shard, "Count": count, "Status": status, "Timestamp": ts}])],
                ignore_index=True
            )
            results_df.sort_values(by=["Shard"], inplace=True, ignore_index=True)

            print(f"  {shard} -> {count} ({status})")

            # Write BOTH Excel and CSV after each shard
            try:
                write_outputs(results_df, args.out, args.csv_out)
            except Exception as e:
                log_exception(logger, shard, e)

            time.sleep(human_jitter(CFG["shard_sleep_base"], CFG["shard_sleep_spread"]))

    except KeyboardInterrupt:
        logger.info("Ctrl+C received. Saving partial results and exiting...")
        try:
            write_outputs(results_df, args.out, args.csv_out)
        except Exception as e:
            log_exception(logger, "CTRL_C_SAVE", e)
    finally:
        try:
            driver.quit()
        except Exception:
            pass
        logger.info("=== Ohio Shard Counter finished ===")

if __name__ == "__main__":
    main()
