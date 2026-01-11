#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Ohio Nurse Aide Registry scraper

- Sharding (A -> Aa..Az etc.), resume support
- Robust submit (handles 'no records' alert), overlay-safe clicks
- Pager to 200/page (UI first, then Kendo JS), virtual-scroll harvesting
- For each row: click Details -> parse fields -> click "Show List Results" -> continue
- Per-shard CSV includes selected detail fields
- Per-shard JSONL saves full details for auditing (optional)
- Merge shard CSVs (union of columns) + optional Excel
- ChromeDriver startup hardened; quiet teardown
- ✅ Graceful stop mid-execution: press Ctrl+C once (or create --stop-file); press Ctrl+C twice to force-exit
- ✅ --clear-stop flag to remove stale stop file on startup
- ✅ safe_submit_search() + error-guarded run_and_mark() so a bad shard won't kill the whole run
- ✅ --fast mode: shorter waits, fewer retries, no page-size forcing, no HTML/JSONL saves, faster virtual scroll
"""

import os, sys, csv, math, time, random, argparse, glob, string as pystring, re, platform, json, signal
from dataclasses import dataclass
from typing import List, Tuple, Optional, Dict

# Optional Excel export
try:
    import pandas as pd
    HAS_PANDAS = True
except Exception:
    HAS_PANDAS = False

# Selenium
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait, Select
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver import ActionChains
from selenium.common.exceptions import (
    TimeoutException, StaleElementReferenceException, NoSuchElementException,
    InvalidSessionIdException, WebDriverException, ElementClickInterceptedException
)

# --- Silence Selenium Service teardown timeouts (monkey-patch) ---
from selenium.webdriver.common import service as _svc_mod
def _quiet_terminate(self):
    try:
        proc = getattr(self, "process", None)
        if proc and proc.poll() is None:
            try:
                proc.terminate(); proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill(); proc.wait(timeout=5)
                except Exception:
                    pass
    finally:
        try:
            self.process = None
        except Exception:
            pass
def _quiet_stop(self):
    try:
        _quiet_terminate(self)
    except Exception:
        try:
            self.process = None
        except Exception:
            pass
_svc_mod.Service._terminate_process = _quiet_terminate
_svc_mod.Service.stop = _quiet_stop
# --- end patch ---

# ---------------- Config (defaults; may be overridden by --fast) ----------------
BASE_URL = "https://nurseaideregistry.odh.ohio.gov/Public/PublicNurseAideSearch"
WAIT_TIME = 30
ROWS_PER_PAGE = 200
MIN_DELAY, MAX_DELAY = 1.5, 3.5
MAX_RETRIES = 4
SAFE_SUBMIT_ATTEMPTS = 3
SOFT_RESTART_EVERY = 250   # pages
STARTUP_STAGGER_MAX = 2.0  # seconds
VIRTUAL_SCROLL_MAX_SWEEPS = 60
FORCE_200_FIRST = True
SAVE_HTML = True
SAVE_JSONL = True
FAST_MODE = False

OUT_DIR = "out"
DETAILS_HTML_DIR = "details_html"
MERGED_CSV = "ohio_registry_numbers.csv"
SUMMARY_CSV = "ohio_letter_summary.csv"
CHECKPOINT = "ohio_finished_shards.txt"
EXCEL_OUT = "ohio_results.xlsx"

# Default graceful-stop sentinel (can be overridden via --stop-file)
DEFAULT_STOP_FILE = ".STOP_OHIO"

# Selected columns stored in per-shard & merged CSVs
SELECTED_COLUMNS = [
    "FirstLetter", "RegistryNumber", "Name",
    "LastKnownEmployer", "EmployerCounty",
    "OriginalApprovalDate", "Expires",
    "EligibleToWork", "RegistryStatus"
]

# Mapping from details labels -> CSV column names
DETAIL_LABEL_MAP = {
    "registry number": "RegistryNumber",
    "name": "Name",
    "last known employer": "LastKnownEmployer",
    "employer county": "EmployerCounty",
    "original approval date": "OriginalApprovalDate",
    "expires": "Expires",
    "eligible to work": "EligibleToWork",
    "registry status": "RegistryStatus",
}

# ---------------- Utils ----------------
def apply_fast_mode():
    """Tighten timeouts, trim retries, skip heavy ops for faster runs."""
    global FAST_MODE, WAIT_TIME, MIN_DELAY, MAX_DELAY, MAX_RETRIES, SAFE_SUBMIT_ATTEMPTS
    global SOFT_RESTART_EVERY, VIRTUAL_SCROLL_MAX_SWEEPS, FORCE_200_FIRST, SAVE_HTML, SAVE_JSONL
    FAST_MODE = True
    WAIT_TIME = 12
    MIN_DELAY, MAX_DELAY = 0.15, 0.45
    MAX_RETRIES = 2
    SAFE_SUBMIT_ATTEMPTS = 2
    SOFT_RESTART_EVERY = 999_999  # effectively disable planned soft restarts
    VIRTUAL_SCROLL_MAX_SWEEPS = 20
    FORCE_200_FIRST = False       # don't try to force 200/page; just harvest quickly
    SAVE_HTML = False             # don't dump details HTML
    SAVE_JSONL = False            # don't save full details JSONL
    print("⚡ Fast mode: shorter waits, fewer retries, no page-size forcing, no HTML/JSONL saves.")

def human_delay(base=None):
    time.sleep(base if base else random.uniform(MIN_DELAY, MAX_DELAY))

def load_lines(path: str) -> List[str]:
    if not os.path.exists(path): return []
    with open(path, "r", encoding="utf-8") as f:
        return [ln.strip() for ln in f if ln.strip()]

def save_line(path: str, text: str):
    with open(path, "a", encoding="utf-8") as f:
        f.write(text + "\n")

def ensure_dir(path: str):
    os.makedirs(path, exist_ok=True)

def sanitize_sheet_name(name: str) -> str:
    bad = '[]:*?/\\'
    out = ''.join(c for c in name if c not in bad)
    return out[:31] if out else "Sheet"

def retryable(name):
    def deco(fn):
        def wrap(*args, **kwargs):
            delay = 1.0
            for attempt in range(1, MAX_RETRIES + 1):
                try:
                    return fn(*args, **kwargs)
                except (TimeoutException, StaleElementReferenceException, NoSuchElementException) as e:
                    if attempt == MAX_RETRIES:
                        print(f"❌ {name} failed after {attempt} attempts: {e}")
                        raise
                    print(f"↻ Retry {name} ({attempt}/{MAX_RETRIES})")
                    time.sleep(delay); delay *= 1.8
        return wrap
    return deco

def append_jsonl(path: str, obj: dict):
    if not SAVE_JSONL:
        return
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")

# ---------- Graceful stop helpers ----------
def create_stop_file(stop_file: str):
    try:
        with open(stop_file, "w", encoding="utf-8") as f:
            f.write(str(time.time()))
    except Exception:
        pass

def should_stop(stop_file: str) -> bool:
    return os.path.exists(stop_file)

def maybe_clear_stop_file(path: str, clear: bool):
    if clear and os.path.exists(path):
        try:
            os.remove(path)
            print(f"🧹 Cleared stop file: {path}")
        except Exception as e:
            print(f"⚠️ Could not remove stop file '{path}': {e}")

_SIG_COUNT = 0
def install_signal_handlers(stop_file: str):
    """Ctrl+C once -> request graceful stop (create stop_file). Twice -> force exit."""
    def handler(signum, frame):
        global _SIG_COUNT
        _SIG_COUNT += 1
        if _SIG_COUNT == 1:
            create_stop_file(stop_file)
            print(
                f"\n🛑 Received signal ({signum}). Graceful stop requested — "
                f"workers will finish current record/page and exit. "
                f"(created '{stop_file}'). Press Ctrl+C again to force exit."
            )
        else:
            print("\n⛔ Force exit now.")
            try:
                sys.stdout.flush(); sys.stderr.flush()
            except Exception:
                pass
            os._exit(1)
    for s in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(s, handler)
        except Exception:
            pass

# ---------------- Overlay/Click helpers ----------------
def wait_overlays_clear(driver, timeout=10) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            overlays = driver.find_elements(By.CSS_SELECTOR, ".k-overlay, .k-loading-mask, .modal-backdrop")
            if not any(o.is_displayed() for o in overlays):
                return True
        except Exception:
            return True
        time.sleep(0.2)
    return False

def robust_click(driver, elem, wait_after=0.25):
    try:
        elem.click(); time.sleep(wait_after); return
    except (ElementClickInterceptedException, StaleElementReferenceException):
        pass
    # clear overlays and try scrolling + action chains
    wait_overlays_clear(driver, timeout=8)
    try:
        driver.execute_script("try{arguments[0].scrollIntoView({block:'center'});}catch(e){}", elem)
    except Exception:
        pass
    try:
        ActionChains(driver).move_to_element(elem).pause(0.05).click().perform()
        time.sleep(wait_after); return
    except Exception:
        pass
    # last resort: JS click
    try:
        driver.execute_script("try{arguments[0].click();}catch(e){}", elem)
        time.sleep(wait_after); return
    except Exception:
        pass

# ---------------- Pager helpers ----------------
def pager_info_text(driver) -> str:
    try:
        return driver.find_element(By.CSS_SELECTOR, "span.k-pager-info.k-label").text
    except:
        return ""

def page_window_size_from_pager(driver) -> Optional[int]:
    txt = pager_info_text(driver)  # "1 – 200 of 48005 items"
    m = re.search(r"(\d+)\s*[\u2013-]\s*(\d+)\s+of", txt or "")
    if not m: return None
    start, end = int(m.group(1).replace(",", "")), int(m.group(2).replace(",", ""))
    return end - start + 1

def parse_total_items(text: str) -> Optional[int]:
    m = re.search(r"of\s+([\d,]+)\s+items", text or "")
    if not m: return None
    try: return int(m.group(1).replace(",", ""))
    except: return None

def force_page_size_via_js(driver, n=ROWS_PER_PAGE) -> bool:
    script = r"""
    (function(n){
      try {
        var gridEl = document.querySelector("[data-role='grid']");
        if (!gridEl || !window.kendo) return false;
        var $k = kendo.jQuery || kendo.$ || null;
        var grid = null;
        if ($k) {
          var widget = $k(gridEl).data("kendoGrid");
          if (widget) grid = widget;
        }
        if (!grid && kendo.widgetInstance) {
          try { grid = kendo.widgetInstance(gridEl); } catch(e) {}
        }
        if (!grid || !grid.dataSource) return false;
        var ds = grid.dataSource;
        if (ds && typeof ds.pageSize === "function") ds.pageSize(n);
        if (ds && typeof ds.page === "function") ds.page(1);
        if (typeof grid.refresh === "function") grid.refresh();
        return true;
      } catch (e) { return false; }
    })(arguments[0]);
    """
    try:
        ok = driver.execute_script(script, n)
    except Exception:
        return False
    if not ok: return False
    try:
        WebDriverWait(driver, 5).until(lambda d: (page_window_size_from_pager(d) in (n, 0)))
    except TimeoutException:
        return page_window_size_from_pager(driver) in (n, 0)
    return True

# ---------------- State detection & debug ----------------
def page_has_results_or_no_items(driver) -> bool:
    if driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row"): return True
    txt = pager_info_text(driver)
    if "No items" in (txt or ""): return True
    try:
        norec = driver.find_elements(By.CSS_SELECTOR, ".k-grid-norecords, tr.k-grid-norecords")
        if any(el.is_displayed() for el in norec): return True
    except Exception: pass
    return False

def dump_debug(driver, prefix: str, stage: str):
    ensure_dir("debug")
    ts = time.strftime("%Y%m%d_%H%M%S")
    try: driver.save_screenshot(os.path.join("debug", f"{prefix}_{stage}_{ts}.png"))
    except Exception: pass
    try:
        with open(os.path.join("debug", f"{prefix}_{stage}_{ts}.html"), "w", encoding="utf-8") as f:
            f.write(driver.page_source)
    except Exception: pass

# ---------------- Global alert handler ----------------
def handle_global_alert(driver, timeout=10) -> Optional[str]:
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
                try: driver.execute_script("try{ GlobalAlertDialogClose('Ok',''); }catch(e){}")
                except Exception: pass
            wait_overlays_clear(driver, timeout=5)
            return "no_records" if "no records" in txt.lower() else "alert_closed"
        if timeout == 0: return None
        if time.time() >= deadline: return None
        time.sleep(0.1)

def result_poll(driver, total=30, step=0.5):
    deadline = time.time() + total
    while time.time() < deadline:
        got = handle_global_alert(driver, timeout=0)
        if got == "no_records": return "no_records"
        if page_has_results_or_no_items(driver): return "ok"
        time.sleep(step)
    return "timeout"

# ---------------- Search/open ----------------
@retryable("open_search_page")
def open_search_page(driver, wait):
    driver.get(BASE_URL)
    wait.until(EC.presence_of_element_located((By.ID, "FirstName")))

@retryable("submit_search")
def submit_search(driver, wait, prefix: str) -> str:
    open_search_page(driver, wait)
    first_name = wait.until(EC.presence_of_element_located((By.ID, "FirstName")))
    first_name.clear(); first_name.send_keys(prefix)
    # normal click
    wait_overlays_clear(driver, timeout=8)
    search_btn = wait.until(EC.element_to_be_clickable((By.ID, "btPublicNurseAideSearch")))
    robust_click(driver, search_btn)
    try:
        cont = WebDriverWait(driver, WAIT_TIME).until(EC.element_to_be_clickable((By.ID, "btnContinue")))
        robust_click(driver, cont)
    except TimeoutException:
        pass
    try: first_name.send_keys(Keys.ENTER)
    except Exception: pass
    wait_overlays_clear(driver, timeout=8)
    outcome = result_poll(driver, total=WAIT_TIME, step=0.5)
    if outcome != "timeout": return outcome
    # JS fallback
    try: driver.execute_script("try{ if(window.Public && Public.nurseAidesearch) Public.nurseAidesearch(); }catch(e){}")
    except Exception: pass
    try:
        cont = WebDriverWait(driver, 6).until(EC.element_to_be_clickable((By.ID, "btnContinue")))
        robust_click(driver, cont)
    except TimeoutException: pass
    wait_overlays_clear(driver, timeout=8)
    outcome = result_poll(driver, total=WAIT_TIME, step=0.5)
    if outcome != "timeout": return outcome
    # reload
    dump_debug(driver, prefix, "submit_timeout_before_reload")
    driver.get(BASE_URL)
    first_name = WebDriverWait(driver, WAIT_TIME).until(EC.presence_of_element_located((By.ID, "FirstName")))
    first_name.clear(); first_name.send_keys(prefix)
    wait_overlays_clear(driver, timeout=8)
    search_btn = WebDriverWait(driver, WAIT_TIME).until(EC.element_to_be_clickable((By.ID, "btPublicNurseAideSearch")))
    robust_click(driver, search_btn)
    try:
        cont = WebDriverWait(driver, 10).until(EC.element_to_be_clickable((By.ID, "btnContinue")))
        robust_click(driver, cont)
    except TimeoutException: pass
    try: first_name.send_keys(Keys.ENTER)
    except Exception: pass
    wait_overlays_clear(driver, timeout=8)
    outcome = result_poll(driver, total=WAIT_TIME, step=0.5)
    if outcome == "timeout":
        dump_debug(driver, prefix, "submit_timeout_after_reload")
        raise TimeoutException("submit_search timed out after reload")
    return outcome

# NEW: resilient submit wrapper
def safe_submit_search(driver, wait, prefix: str) -> Optional[str]:
    """Try submit_search a few times with backoff. Returns status or None on give-up."""
    for attempt in range(1, SAFE_SUBMIT_ATTEMPTS + 1):
        try:
            return submit_search(driver, wait, prefix)
        except TimeoutException as e:
            print(f"↻ [{prefix}] submit timeout attempt {attempt}/{SAFE_SUBMIT_ATTEMPTS}: {e}")
            time.sleep(1.2 * attempt)
        except WebDriverException as e:
            print(f"↻ [{prefix}] submit WebDriverException attempt {attempt}/{SAFE_SUBMIT_ATTEMPTS}: {e}")
            time.sleep(1.2 * attempt)
    return None

# ---------------- Details scraping ----------------
def save_details_html(prefix: str, reg: str, html: str):
    if not SAVE_HTML:
        return
    ensure_dir(DETAILS_HTML_DIR)
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", f"{prefix}_{reg}")[:120]
    path = os.path.join(DETAILS_HTML_DIR, f"{safe}.html")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(html)
    except Exception:
        pass

def normalize_label(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"[\s\xa0]+", " ", s)
    s = s.rstrip(":")
    return s

def parse_details_page(driver) -> Dict[str, str]:
    """Parse label→span pairs under fieldset#publicNurseAide; also grabs any <tr><th/td>."""
    data: Dict[str, str] = {}
    try:
        root = WebDriverWait(driver, WAIT_TIME).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "#publicNurseAide, fieldset#publicNurseAide"))
        )
    except TimeoutException:
        return data

    # primary pattern: label + span sibling
    for lbl in root.find_elements(By.CSS_SELECTOR, "label"):
        key = normalize_label(lbl.text)
        if not key: continue
        val = ""
        try:
            val = lbl.find_element(By.XPATH, "following-sibling::span[1]").text.strip()
        except Exception:
            pass
        if not val:
            try:
                sibs = lbl.find_elements(By.XPATH, "following-sibling::*[1]")
                if sibs: val = (sibs[0].text or "").strip()
            except Exception:
                pass
        if key:
            data[key] = val

    # fallback table pairs
    try:
        for tr in root.find_elements(By.CSS_SELECTOR, "tr"):
            tds = tr.find_elements(By.CSS_SELECTOR, "th,td")
            if len(tds) >= 2:
                k = normalize_label(tds[0].text)
                v = (tds[-1].text or "").strip()
                if k and v and k not in data:
                    data[k] = v
    except Exception:
        pass

    return data

def details_to_row(prefix: str, name: str, reg: str, details: Dict[str, str]) -> Dict[str, str]:
    """Map details dict (label→value) into our SELECTED_COLUMNS row dict."""
    out = {col: "" for col in SELECTED_COLUMNS}
    out["FirstLetter"] = prefix
    out["RegistryNumber"] = reg
    out["Name"] = name
    for lbl, col in DETAIL_LABEL_MAP.items():
        if col in ("RegistryNumber", "Name"):
            continue
        for k, v in details.items():
            if normalize_label(k) == lbl:
                out[col] = v
                break
    return out

def get_grid_container(driver):
    for sel in [".k-grid-content", ".k-virtual-content", ".k-table-wrap"]:
        try:
            return driver.find_element(By.CSS_SELECTOR, sel)
        except Exception:
            continue
    return None

def click_details_for_reg(driver, reg: str, tries: int = 6) -> bool:
    """
    Robustly click the Details link for a given RegistryNumber.
    Uses single-tick JS XPath click; refinds while scrolling if the grid re-renders.
    """
    container = get_grid_container(driver)

    def js_click_once(rn: str) -> bool:
        script = r"""
        var rn = arguments[0];
        var xp = "//tr[contains(@class,'k-master-row')][td[@data-field='RegistryNumber' and normalize-space(text())='"+rn+"']]//a[contains(@class,'k-grid-Details')]";
        var res = document.evaluate(xp, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue;
        if (res) { res.click(); return true; }
        return false;
        """
        try:
            return bool(driver.execute_script(script, rn))
        except Exception:
            return False

    for attempt in range(1, tries + 1):
        if js_click_once(reg):
            return True

        if container:
            try:
                for _ in range(6):
                    driver.execute_script("arguments[0].scrollTop = arguments[0].scrollTop + arguments[0].clientHeight;", container)
                    time.sleep(0.12)
                    if js_click_once(reg): return True
                driver.execute_script("arguments[0].scrollTop = 0;", container)
                for _ in range(20):
                    if js_click_once(reg): return True
                    driver.execute_script("arguments[0].scrollTop = arguments[0].scrollTop + 200;", container)
                    time.sleep(0.06)
            except StaleElementReferenceException:
                container = get_grid_container(driver)
        time.sleep(0.15 * attempt)

    return False

def show_list_results(driver, wait_timeout=WAIT_TIME) -> bool:
    """
    Return from the details page back to the grid using JS first (no WebElement),
    then poll until rows are present.
    """
    # Try the site function directly
    try:
        driver.execute_script(
            "try{ if(window.Public && Public.nurseAideShowListResults) Public.nurseAideShowListResults(); }catch(e){}"
        )
    except Exception:
        pass

    # Also try clicking the button via JS (no Selenium element handle)
    try:
        driver.execute_script("""
            var b=document.getElementById('btNurseAideShowListResults');
            if(b){ b.click(); }
        """)
    except Exception:
        pass

    # Poll for grid to be back
    end = time.time() + wait_timeout
    while time.time() < end:
        if handle_global_alert(driver, timeout=0):
            pass
        try:
            rows = driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row")
            if rows: return True
        except Exception:
            pass
        time.sleep(0.2)
    return False

def open_and_extract_details_by_reg(driver, reg: str, prefix: str, stop_file: str) -> Dict[str, str]:
    """
    Click Details (robust), wait for details page, parse, click 'Show List Results',
    and restore 200/page + same page number. Retries internally to avoid races.
    Aborts early if graceful stop requested.
    """
    if should_stop(stop_file):
        return {}
    expected_page = get_current_page(driver)

    for attempt in range(1, 5):
        if should_stop(stop_file):
            return {}

        # Ensure grid rows are present
        try:
            if not driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row"):
                WebDriverWait(driver, WAIT_TIME).until(
                    EC.presence_of_all_elements_located((By.CSS_SELECTOR, "tr.k-master-row"))
                )
        except Exception:
            pass

        # JS single-tick click (refinds while scrolling)
        if not click_details_for_reg(driver, reg):
            if attempt == 1:
                return {}
        else:
            wait_overlays_clear(driver, timeout=8)
            time.sleep(0.15)

        # Wait for details UI to exist
        try:
            WebDriverWait(driver, WAIT_TIME).until(
                EC.presence_of_element_located(
                    (By.CSS_SELECTOR, "#publicNurseAide, fieldset#publicNurseAide, #btNurseAideShowListResults")
                )
            )
        except TimeoutException:
            continue

        # Parse details
        details = parse_details_page(driver)
        try: save_details_html(prefix, reg, driver.page_source)
        except Exception: pass

        # ✅ Return to list via JS-first helper
        show_list_results(driver)

        # Re-apply page size & page number if changed
        try:
            WebDriverWait(driver, WAIT_TIME).until(
                EC.presence_of_all_elements_located((By.CSS_SELECTOR, "tr.k-master-row"))
            )
        except TimeoutException:
            pass

        win = page_window_size_from_pager(driver)
        if FORCE_200_FIRST and (win not in (ROWS_PER_PAGE, 0)):
            if not set_rows_per_page_safely(driver, WebDriverWait(driver, WAIT_TIME), ROWS_PER_PAGE):
                force_page_size_via_js(driver, ROWS_PER_PAGE)

        if expected_page:
            cur = get_current_page(driver)
            if cur and expected_page != cur:
                goto_page(driver, WebDriverWait(driver, WAIT_TIME), expected_page)

        return details

    # All attempts failed
    return {}

# ---------------- Grid paging ----------------
def set_rows_per_page_safely(driver, wait, n=ROWS_PER_PAGE) -> bool:
    try:
        sel = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, ".k-pager-sizes select")))
        before = len(driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row"))
        Select(sel).select_by_value(str(n))
        wait.until(lambda d: len(d.find_elements(By.CSS_SELECTOR, "tr.k-master-row")) != before
                   or "No items" in pager_info_text(d))
        return True
    except Exception:
        pass
    try:
        ddl = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, ".k-pager-sizes .k-dropdownlist, .k-pager-sizes .k-picker")))
        ddl.click()
        opt = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, f".k-animation-container .k-list [data-value='{n}']")))
        opt.click()
        wait.until(EC.presence_of_all_elements_located((By.CSS_SELECTOR, "tr.k-master-row")))
        return True
    except Exception:
        pass
    return False

def get_total_pages(driver, rows_per_page=ROWS_PER_PAGE) -> Tuple[Optional[int], Optional[int]]:
    txt = pager_info_text(driver)
    total = parse_total_items(txt)
    if total is None: return None, None
    return total, math.ceil(total / rows_per_page) if total else 0

def get_current_page(driver) -> Optional[int]:
    try:
        sel = driver.find_element(By.CSS_SELECTOR, ".k-pager-numbers .k-selected, .k-pager-numbers .k-state-selected")
        return int(sel.text.strip())
    except Exception:
        pass
    try:
        inp = driver.find_element(By.CSS_SELECTOR, ".k-pager-input input")
        return int(inp.get_attribute("value") or "1")
    except Exception:
        return None

def goto_page(driver, wait, page_no: int) -> bool:
    try:
        inp = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, ".k-pager-input input")))
        inp.clear(); inp.send_keys(str(page_no)); inp.send_keys(Keys.ENTER)
        wait.until(EC.presence_of_all_elements_located((By.CSS_SELECTOR, "tr.k-master-row")))
        return True
    except Exception:
        pass
    try:
        nums = driver.find_elements(By.CSS_SELECTOR, ".k-pager-numbers a[aria-label]")
        for a in nums:
            if a.text.strip() == str(page_no):
                a.click()
                WebDriverWait(driver, WAIT_TIME).until(EC.presence_of_all_elements_located((By.CSS_SELECTOR, "tr.k-master-row")))
                return True
    except Exception:
        pass
    try:
        current = get_current_page(driver) or 1
        while current < page_no:
            if not click_next_page(driver, WebDriverWait(driver, WAIT_TIME)): return False
            current = get_current_page(driver) or (current + 1)
        return True
    except Exception:
        return False

def click_next_page(driver, wait) -> bool:
    try:
        next_btn = driver.find_element(By.CSS_SELECTOR, "a[aria-label='Go to the next page']")
        classes = next_btn.get_attribute("class").lower()
        if "k-state-disabled" in classes or "k-disabled" in classes: return False
        last_key = None
        rows = driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row")
        if rows:
            try:
                last_key = rows[-1].find_element(By.CSS_SELECTOR, "td[data-field='RegistryNumber']").text.strip()
            except: pass
        next_btn.click()
        def changed(d):
            new_rows = d.find_elements(By.CSS_SELECTOR, "tr.k-master-row")
            if not new_rows: return False
            try:
                key = new_rows[-1].find_element(By.CSS_SELECTOR, "td[data-field='RegistryNumber']").text.strip()
                return key != last_key
            except: return False
        WebDriverWait(driver, WAIT_TIME).until(changed)
        return True
    except Exception:
        return False

# -------- Virtualized-grid aware page scrape --------
def scrape_current_page(driver, prefix: str, stop_file: str) -> List[Tuple[str, str, str]]:
    out: List[Tuple[str, str, str]] = []
    seen: set = set()
    container = get_grid_container(driver)

    def harvest() -> int:
        if should_stop(stop_file): return 0
        added = 0
        rows = driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row, tr.k-alt.k-master-row")
        for row in rows:
            if should_stop(stop_file): break
            try:
                reg = row.find_element(By.CSS_SELECTOR, "td[data-field='RegistryNumber']").text.strip()
                name = row.find_element(By.CSS_SELECTOR, "td[data-field='Name']").text.strip()
                if reg and reg not in seen:
                    seen.add(reg); out.append((prefix, name, reg)); added += 1
            except Exception:
                continue
        return added

    harvest()
    if container and not should_stop(stop_file):
        last_count, stagnation = -1, 0
        for _ in range(VIRTUAL_SCROLL_MAX_SWEEPS):
            if should_stop(stop_file): break
            driver.execute_script("arguments[0].scrollTop = arguments[0].scrollTop + arguments[0].clientHeight;", container)
            WebDriverWait(driver, WAIT_TIME).until(lambda d: len(d.find_elements(By.CSS_SELECTOR, "tr.k-master-row")) > 0)
            human_delay(0.25 if FAST_MODE else 0.3)
            harvest()
            stagnation = stagnation + 1 if len(out) == last_count else 0
            last_count = len(out)
            if len(out) >= ROWS_PER_PAGE or stagnation >= (2 if FAST_MODE else 3): break
        try: driver.execute_script("arguments[0].scrollTop = 0;", container)
        except Exception: pass

    return out

# ---------------- Driver factory ----------------
def _maybe_set_chrome_binary(opt: Options):
    for p in [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    ]:
        if os.path.exists(p):
            opt.binary_location = p; return

def _scan_wdm_chromedriver() -> Optional[str]:
    base = os.path.expanduser("~/.wdm/drivers/chromedriver")
    if not os.path.isdir(base): return None
    for root, _, files in os.walk(base):
        if "chromedriver" in files:
            path = os.path.join(root, "chromedriver")
            try:
                st = os.stat(path)
                if not (st.st_mode & 0o111): os.chmod(path, st.st_mode | 0o111)
            except Exception: pass
            return path
    return None

def make_driver(user_agent: Optional[str] = None, proxy: Optional[str] = None) -> webdriver.Chrome:
    chrome_options = Options()
    chrome_options.add_argument("--headless")
    chrome_options.add_argument("--disable-gpu")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--window-size=1365,900")
    chrome_options.add_argument("--disable-blink-features=AutomationControlled")
    chrome_options.add_argument("--disable-infobars")
    chrome_options.add_argument("--lang=en-US,en")
    chrome_options.add_argument("--force-device-scale-factor=1")
    chrome_options.add_argument("--high-dpi-support=1")
    if user_agent: chrome_options.add_argument(f"--user-agent={user_agent}")
    if proxy: chrome_options.add_argument(f"--proxy-server={proxy}")
    _maybe_set_chrome_binary(chrome_options)
    time.sleep(random.uniform(0, STARTUP_STAGGER_MAX))

    last_err: Optional[Exception] = None
    for attempt in range(1, 5):
        try:
            return webdriver.Chrome(options=chrome_options)
        except WebDriverException as e:
            last_err = e; time.sleep(0.8 * attempt)

    wdm_driver = _scan_wdm_chromedriver()
    if wdm_driver:
        for attempt in range(1, 4):
            try:
                svc = Service(wdm_driver)
                return webdriver.Chrome(service=svc, options=chrome_options)
            except WebDriverException as e:
                last_err = e; time.sleep(0.8 * attempt)

    raise WebDriverException(f"Failed to start ChromeDriver. Last error: {last_err}")

def hard_stop_driver(driver):
    try: driver.quit()
    except Exception: pass
    try:
        svc = getattr(driver, "service", None)
        proc = getattr(svc, "process", None)
        if proc:
            try: proc.terminate(); proc.wait(timeout=5)
            except Exception:
                try: proc.kill(); proc.wait(timeout=5)
                except Exception: pass
        try: svc.process = None
        except Exception: pass
    except Exception: pass

# ---------------- Worker ----------------
@dataclass
class WorkerConfig:
    prefix: str
    out_dir: str
    ua: Optional[str]
    proxy: Optional[str]
    stop_file: str

def run_shard(cfg: WorkerConfig) -> Dict[str, int]:
    shard_csv = os.path.join(cfg.out_dir, f"ohio_{cfg.prefix}.csv")
    details_jsonl = os.path.join(cfg.out_dir, f"ohio_{cfg.prefix}_details.jsonl")
    ensure_dir(cfg.out_dir)

    if should_stop(cfg.stop_file):
        print(f"🛑 [{cfg.prefix}] stop requested before start; skipping.")
        return {"TotalRecords": 0, "PagesScraped": 0, "EstimatedTotalPages": 0}

    driver = make_driver(cfg.ua, cfg.proxy)
    wait = WebDriverWait(driver, WAIT_TIME)

    total_saved, pages_scraped, pages_since_restart = 0, 0, 0
    try:
        print(f"\n🔎 [{cfg.prefix}] starting (UA={'set' if cfg.ua else 'default'}, PROXY={'set' if cfg.proxy else 'none'})")
        status = safe_submit_search(driver, wait, cfg.prefix)
        if status is None:
            print(f"❌ [{cfg.prefix}] submit failed after retries — skipping shard.")
            with open(shard_csv, "w", newline="", encoding="utf-8") as f:
                csv.DictWriter(f, fieldnames=SELECTED_COLUMNS).writeheader()
            return {"TotalRecords": 0, "PagesScraped": 0, "EstimatedTotalPages": "SubmitFailed"}

        if status == "no_records" or "No items" in pager_info_text(driver):
            print(f"⚠️ [{cfg.prefix}] no results.")
            with open(shard_csv, "w", newline="", encoding="utf-8") as f:
                csv.DictWriter(f, fieldnames=SELECTED_COLUMNS).writeheader()
            return {"TotalRecords": 0, "PagesScraped": 0, "EstimatedTotalPages": 0}

        if FORCE_200_FIRST:
            ui_ok = set_rows_per_page_safely(driver, wait, ROWS_PER_PAGE)
            win = page_window_size_from_pager(driver)
            if not ui_ok or (win not in (ROWS_PER_PAGE, 0)):
                if force_page_size_via_js(driver, ROWS_PER_PAGE):
                    print(f"✅ [{cfg.prefix}] forced {ROWS_PER_PAGE}/page via JS")
                else:
                    print(f"⚠️ [{cfg.prefix}] could not force rows/page; relying on virtual-scroll harvesting")
        else:
            print(f"⚡ [{cfg.prefix}] fast mode: skipping page-size forcing; using quick virtual-scroll harvesting")

        total_items, total_pages = get_total_pages(driver, ROWS_PER_PAGE)
        if total_items is not None:
            print(f"📊 [{cfg.prefix}] {total_items} records ≈ {total_pages} pages")
        else:
            print(f"⚠️ [{cfg.prefix}] total unknown; will paginate until 'next' disabled")

        with open(shard_csv, "w", newline="", encoding="utf-8") as f:
            csv.DictWriter(f, fieldnames=SELECTED_COLUMNS).writeheader()

        while True:
            if should_stop(cfg.stop_file):
                print(f"🛑 [{cfg.prefix}] stop requested — exiting page loop.")
                break

            current_page = get_current_page(driver) or (pages_scraped + 1)

            try:
                _ = driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row")
            except InvalidSessionIdException:
                print(f"♻️ [{cfg.prefix}] Chrome died. Restarting & resuming page {current_page}…")
                hard_stop_driver(driver)
                driver = make_driver(cfg.ua, cfg.proxy)
                wait = WebDriverWait(driver, WAIT_TIME)
                status = safe_submit_search(driver, wait, cfg.prefix)
                if status is None or status == "no_records":
                    break
                if FORCE_200_FIRST:
                    if not set_rows_per_page_safely(driver, wait, ROWS_PER_PAGE):
                        force_page_size_via_js(driver, ROWS_PER_PAGE)
                goto_page(driver, wait, current_page)

            # harvest rows on this page
            page_rows = scrape_current_page(driver, cfg.prefix, cfg.stop_file)

            # For each row, open details and write selected fields
            if page_rows:
                with open(shard_csv, "a", newline="", encoding="utf-8") as f:
                    w = csv.DictWriter(f, fieldnames=SELECTED_COLUMNS)
                    for (_pfx, name, reg) in page_rows:
                        if should_stop(cfg.stop_file):
                            print(f"🛑 [{cfg.prefix}] stop requested — breaking record loop.")
                            break
                        try:
                            details = open_and_extract_details_by_reg(driver, reg, cfg.prefix, cfg.stop_file)
                            if details and SAVE_JSONL:
                                full = {"FirstLetter": cfg.prefix, "Name": name, "RegistryNumber": reg}
                                full.update(details)
                                append_jsonl(details_jsonl, full)
                            row = details_to_row(cfg.prefix, name, reg, details or {})
                            w.writerow(row)
                            total_saved += 1
                        except Exception as e:
                            print(f"⚠️ [{cfg.prefix}] details failed for {reg}: {e}")

            pages_scraped += 1
            pages_since_restart += 1

            if should_stop(cfg.stop_file):
                print(f"🛑 [{cfg.prefix}] stop requested — leaving after page {current_page}.")
                break

            if total_pages and pages_scraped >= total_pages:
                break

            if not FAST_MODE and pages_since_restart >= SOFT_RESTART_EVERY:
                target = (get_current_page(driver) or current_page) + 1
                print(f"🧼 [{cfg.prefix}] soft restart at page {target-1} → resume {target}")
                hard_stop_driver(driver)
                driver = make_driver(cfg.ua, cfg.proxy)
                wait = WebDriverWait(driver, WAIT_TIME)
                status = safe_submit_search(driver, wait, cfg.prefix)
                if status is None or status == "no_records":
                    break
                if FORCE_200_FIRST:
                    if not set_rows_per_page_safely(driver, wait, ROWS_PER_PAGE):
                        force_page_size_via_js(driver, ROWS_PER_PAGE)
                goto_page(driver, wait, target)
                pages_since_restart = 0
                continue

            if not click_next_page(driver, wait):
                break

            human_delay()

        print(f"✅ [{cfg.prefix}] done: {total_saved} records, {pages_scraped} pages")
        return {
            "TotalRecords": total_saved,
            "PagesScraped": pages_scraped,
            "EstimatedTotalPages": total_pages if total_pages is not None else "Unknown"
        }
    finally:
        hard_stop_driver(driver)

# ---- Top-level for pools (now guarded) ----
def run_and_mark(cfg: WorkerConfig, summary_csv: str, checkpoint_path: str) -> int:
    try:
        stats = run_shard(cfg)
    except Exception as e:
        print(f"💥 [{cfg.prefix}] unhandled error: {e}")
        stats = {"TotalRecords": 0, "PagesScraped": 0, "EstimatedTotalPages": f"Error: {type(e).__name__}"}
    finally:
        try:
            append_summary(cfg.prefix, stats, summary_csv)
        except Exception:
            pass
        try:
            save_line(checkpoint_path, cfg.prefix)
        except Exception:
            pass
    return stats.get("TotalRecords", 0)

# ---------------- Sharding ----------------
def build_prefixes(args) -> List[str]:
    if args.prefixes: return args.prefixes
    if args.letter:
        depth = args.shard_depth
        if depth == 1: return [args.letter.upper()]
        tails = [""]
        for _ in range(depth - 1):
            tails = [p + c for p in tails for c in pystring.ascii_lowercase]
        return [args.letter.upper() + t for t in tails]
    return [chr(65 + i) for i in range(26)]

def filter_resume(prefixes: List[str], checkpoint: str) -> List[str]:
    done = set(load_lines(checkpoint))
    return [p for p in prefixes if p not in done]

def load_pool(file_path: Optional[str]) -> List[str]:
    if not file_path: return []
    return load_lines(file_path)

def pick_from_pool(pool: List[str]) -> Optional[str]:
    return random.choice(pool) if pool else None

# ---------------- Merge & Export ----------------
def merge_shard_csvs(out_dir: str, merged_csv: str):
    files = sorted(glob.glob(os.path.join(out_dir, "ohio_*.csv")))
    files = [f for f in files if not f.endswith("_details.jsonl")]
    if not files:
        print("ℹ️ No shard CSVs to merge.")
        return
    # First pass: union of fieldnames
    fieldnames = set()
    for fp in files:
        with open(fp, newline="", encoding="utf-8") as f:
            r = csv.DictReader(f)
            fieldnames.update(r.fieldnames or [])
    # keep SELECTED_COLUMNS order first
    fieldnames = [fn for fn in SELECTED_COLUMNS if fn in fieldnames] + [fn for fn in fieldnames if fn not in SELECTED_COLUMNS]

    # Write merged
    total = 0
    with open(merged_csv, "w", newline="", encoding="utf-8") as out_f:
        w = csv.DictWriter(out_f, fieldnames=fieldnames)
        w.writeheader()
        for fp in files:
            with open(fp, newline="", encoding="utf-8") as f:
                r = csv.DictReader(f)
                for row in r:
                    if not row.get("RegistryNumber"):  # skip header/empties
                        continue
                    w.writerow({k: row.get(k, "") for k in fieldnames})
                    total += 1
    print(f"🧩 Merged {len(files)} shard files → {merged_csv} ({total} rows)")

def export_excel_per_prefix(merged_csv: str, excel_out: str):
    if not HAS_PANDAS:
        print("ℹ️ Pandas/xlsxwriter not installed; skipping Excel export.")
        return
    df = pd.read_csv(merged_csv)
    with pd.ExcelWriter(excel_out, engine="xlsxwriter") as xw:
        for prefix, g in df.groupby("FirstLetter"):
            sheet = sanitize_sheet_name(str(prefix))
            g.to_excel(xw, index=False, sheet_name=sheet)
    print(f"📗 Excel written: {excel_out}")

def append_summary(prefix: str, stats: Dict[str,int], summary_csv: str):
    headers = ["Letter", "TotalRecords", "PagesScraped", "EstimatedTotalPages"]
    exists = os.path.exists(summary_csv)
    with open(summary_csv, "a" if exists else "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=headers)
        if not exists: w.writeheader()
        w.writerow({
            "Letter": prefix,
            "TotalRecords": stats.get("TotalRecords", 0),
            "PagesScraped": stats.get("PagesScraped", 0),
            "EstimatedTotalPages": stats.get("EstimatedTotalPages", "Unknown")
        })

# ---------------- Orchestration ----------------
def main():
    parser = argparse.ArgumentParser(description="Ohio Nurse Aide scraper with details extraction.")
    subset = parser.add_mutually_exclusive_group()
    subset.add_argument("--letter", help="Single starting letter A–Z (combine with --shard-depth).")
    subset.add_argument("--prefixes", nargs="*", help="Explicit prefixes to scrape (e.g., A M Aa Ab).")
    parser.add_argument("--shard-depth", type=int, default=1, help="If --letter: 1='A', 2='Aa..Az', 3='Aaa..Azz', etc.")
    parser.add_argument("--parallel", type=int, default=1, help="Degree of parallelism.")
    parser.add_argument("--resume", action="store_true", help=f"Skip shards present in checkpoint ({CHECKPOINT}).")
    parser.add_argument("--out-dir", default=OUT_DIR, help="Directory for per-shard CSVs/JSONLs.")
    parser.add_argument("--merged-csv", default=MERGED_CSV, help="Path for merged CSV (union of columns).")
    parser.add_argument("--summary-csv", default=SUMMARY_CSV, help="Path for per-shard summary CSV.")
    parser.add_argument("--excel-out", default=EXCEL_OUT, help="Excel file path (one sheet per prefix).")
    parser.add_argument("--ua-pool", help="File with one User-Agent per line (rotated per shard).")
    parser.add_argument("--proxy-pool", help="File with one proxy per line (http://user:pass@ip:port).")
    parser.add_argument("--pool", choices=["threads","processes"],
                        default=("threads" if platform.system() == "Darwin" else "processes"),
                        help="Execution pool type (threads recommended on macOS).")
    parser.add_argument("--stop-file", default=DEFAULT_STOP_FILE,
                        help=f"Path to a file; create it to request graceful shutdown (default: {DEFAULT_STOP_FILE}).")
    parser.add_argument("--clear-stop", action="store_true",
                        help="Delete the stop-file at startup if it exists (default: do nothing).")
    parser.add_argument("--fast", action="store_true",
                        help="Fast mode: shorter waits, fewer retries, skip 200/page forcing, no HTML/JSONL saves.")
    args = parser.parse_args()

    # Fast mode tweaks up front
    if args.fast:
        apply_fast_mode()

    # Clear stop file if requested, then install handlers
    maybe_clear_stop_file(args.stop_file, args.clear_stop)
    install_signal_handlers(args.stop_file)
    print(
        f"ℹ️ To stop early: press Ctrl+C once (graceful) or create '{args.stop_file}'. "
        "Press Ctrl+C twice to force exit."
    )

    ensure_dir(args.out_dir); ensure_dir(DETAILS_HTML_DIR)

    prefixes = build_prefixes(args)
    if args.resume:
        prefixes = filter_resume(prefixes, CHECKPOINT)
    if not prefixes:
        print("Nothing to do (empty worklist after resume filter).")
        return

    uas = load_pool(args.ua_pool)
    proxies = load_pool(args.proxy_pool)

    work = [WorkerConfig(prefix=pfx,
                         out_dir=args.out_dir,
                         ua=pick_from_pool(uas),
                         proxy=pick_from_pool(proxies),
                         stop_file=args.stop_file)
            for pfx in prefixes]

    total = 0
    if args.parallel > 1:
        if args.pool == "threads":
            from multiprocessing.dummy import Pool as ThreadPool
            try:
                with ThreadPool(processes=args.parallel) as pool:
                    results = pool.starmap(run_and_mark, [(cfg, args.summary_csv, CHECKPOINT) for cfg in work])
            except KeyboardInterrupt:
                print("\n🛑 KeyboardInterrupt caught — requested graceful stop. Waiting for workers to notice…")
                time.sleep(2)
                results = []
        else:
            from multiprocessing import get_context
            ctx = get_context("spawn")
            try:
                with ctx.Pool(processes=args.parallel) as pool:
                    results = pool.starmap(run_and_mark, [(cfg, args.summary_csv, CHECKPOINT) for cfg in work])
            except KeyboardInterrupt:
                print("\n🛑 KeyboardInterrupt caught — requested graceful stop. Waiting for workers to exit…")
                create_stop_file(args.stop_file)
                time.sleep(2)
                results = []
        total = sum(results) if results else 0
        print(f"\n✅ Parallel scrape done. Shards: {len(results)}, Records: {total}")
    else:
        try:
            for cfg in work:
                if should_stop(args.stop_file):
                    print("🛑 Stop requested — ending before next shard.")
                    break
                total += run_and_mark(cfg, args.summary_csv, CHECKPOINT)
            print(f"\n✅ Serial scrape done. Shards: {len(work)}, Records: {total}")
        except KeyboardInterrupt:
            print("\n🛑 KeyboardInterrupt — graceful stop requested.")
            create_stop_file(args.stop_file)

    # Merge whatever we have so far
    merge_shard_csvs(args.out_dir, args.merged_csv)
    export_excel_per_prefix(args.merged_csv, args.excel_out)
    print("🎉 All done.")

if __name__ == "__main__":
    main()
