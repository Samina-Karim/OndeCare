#!/usr/bin/env python3
"""
Ohio Nurse Aide Registry scraper
- Sharding (A -> Aa..Az etc.)
- Parallel workers (threads by default on macOS) with optional UA/proxy rotation
- Robust Kendo pager handling (200/page) + JS force if needed
- Handles Kendo overlays (overlay-safe click)
- Virtualized grid support (scroll loads ~200 rows)
- Auto-restart & resume on browser crash; soft restarts every N pages
- Per-shard CSVs, merged CSV, optional Excel (one sheet per prefix)
- Clean teardown + Selenium Service teardown monkey-patch
- Driver startup hardened: prefer Selenium Manager, fallback to any chromedriver in ~/.wdm
"""

import os, sys, csv, math, time, random, argparse, glob, string, re, platform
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
    InvalidSessionIdException, WebDriverException, ElementClickInterceptedException,
    JavascriptException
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
        try: self.process = None
        except Exception: pass

def _quiet_stop(self):
    try:
        _quiet_terminate(self)
    except Exception:
        try: self.process = None
        except Exception: pass

_svc_mod.Service._terminate_process = _quiet_terminate
_svc_mod.Service.stop = _quiet_stop
# --- end patch ---

# ---------------- Config ----------------
BASE_URL = "https://nurseaideregistry.odh.ohio.gov/Public/PublicNurseAideSearch"
WAIT_TIME = 30
ROWS_PER_PAGE = 200
MIN_DELAY, MAX_DELAY = 1.5, 3.5
MAX_RETRIES = 4
SOFT_RESTART_EVERY = 250   # pages
STARTUP_STAGGER_MAX = 2.0  # seconds, to de-synchronize driver launches

OUT_DIR = "out"
MERGED_CSV = "ohio_registry_numbers.csv"
SUMMARY_CSV = "ohio_letter_summary.csv"
CHECKPOINT = "ohio_finished_shards.txt"
EXCEL_OUT = "ohio_results.xlsx"

# ---------------- Utils ----------------
def human_delay(base=None):
    time.sleep(base if base else random.uniform(MIN_DELAY, MAX_DELAY))

def load_lines(path: str) -> List[str]:
    if not os.path.exists(path):
        return []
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

# ---------------- Overlay/Click helpers ----------------
def wait_overlays_clear(driver, timeout=10) -> bool:
    """Wait until Kendo overlays/loaders/backdrops are gone."""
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

def robust_click(driver, elem, wait_after=0.3):
    """Click even if overlays or positioning get in the way."""
    try:
        elem.click(); time.sleep(wait_after); return
    except ElementClickInterceptedException:
        pass
    wait_overlays_clear(driver, timeout=8)
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", elem)
    except Exception:
        pass
    try:
        ActionChains(driver).move_to_element(elem).pause(0.05).click().perform()
        time.sleep(wait_after); return
    except Exception:
        pass
    driver.execute_script("arguments[0].click();", elem)
    time.sleep(wait_after)

# ---------------- Pager helpers ----------------
def pager_info_text(driver) -> str:
    try:
        return driver.find_element(By.CSS_SELECTOR, "span.k-pager-info.k-label").text
    except:
        return ""

def page_window_size_from_pager(driver) -> Optional[int]:
    txt = pager_info_text(driver)  # e.g., "1 – 200 of 48005 items"
    m = re.search(r"(\d+)\s*[\u2013-]\s*(\d+)\s+of", txt or "")
    if not m:
        return None
    start, end = int(m.group(1).replace(",", "")), int(m.group(2).replace(",", ""))
    return end - start + 1

def parse_total_items(text: str) -> Optional[int]:
    m = re.search(r"of\s+([\d,]+)\s+items", text or "")
    if not m:
        return None
    try:
        return int(m.group(1).replace(",", ""))
    except:
        return None

def force_page_size_via_js(driver, wait, n=ROWS_PER_PAGE) -> bool:
    """Safer Kendo pageSize force: prefers kendo.jQuery, avoids global $, swallows JS errors."""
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
      } catch (e) {
        return false;
      }
    })(arguments[0]);
    """
    try:
        ok = driver.execute_script(script, n)
    except (JavascriptException, Exception):
        return False

    if not ok:
        return False

    try:
        WebDriverWait(driver, 5).until(lambda d: (page_window_size_from_pager(d) in (n, 0)))
    except TimeoutException:
        return page_window_size_from_pager(driver) in (n, 0)

    return True

# ---------------- Result-state detection & debug ----------------
def page_has_results_or_no_items(driver) -> bool:
    if driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row"):
        return True
    txt = pager_info_text(driver)
    if "No items" in (txt or ""):
        return True
    try:
        norec = driver.find_elements(By.CSS_SELECTOR, ".k-grid-norecords, tr.k-grid-norecords")
        if any(el.is_displayed() for el in norec):
            return True
    except Exception:
        pass
    return False

def wait_for_result_state(driver, timeout=30):
    WebDriverWait(driver, timeout).until(lambda d: page_has_results_or_no_items(d))

def dump_debug(driver, prefix: str, stage: str):
    os.makedirs("debug", exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    png = os.path.join("debug", f"{prefix}_{stage}_{ts}.png")
    html = os.path.join("debug", f"{prefix}_{stage}_{ts}.html")
    try:
        driver.save_screenshot(png)
    except Exception:
        pass
    try:
        with open(html, "w", encoding="utf-8") as f:
            f.write(driver.page_source)
    except Exception:
        pass
    print(f"🪵 [{prefix}] debug saved → {png}, {html}")

# ---------------- Global alert handler (JS-driven) ----------------
def handle_global_alert(driver, timeout=10) -> Optional[str]:
    """
    Detect 'globalAlertWindow' (Kendo dialog). Click OK if visible.
    Returns: 'no_records' | 'alert_closed' | None
    """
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
            wait_overlays_clear(driver, timeout=5)
            return "no_records" if "no records" in txt.lower() else "alert_closed"

        if timeout == 0:
            return None
        if time.time() >= deadline:
            return None
        time.sleep(0.1)

def result_poll(driver, total=30, step=0.5):
    """
    Poll for an outcome after submitting: rows loaded, 'No items', or global alert.
    Returns: 'ok' | 'no_records' | 'timeout'
    """
    deadline = time.time() + total
    while time.time() < deadline:
        got = handle_global_alert(driver, timeout=0)  # non-blocking peek
        if got == "no_records":
            return "no_records"
        if page_has_results_or_no_items(driver):
            return "ok"
        time.sleep(step)
    return "timeout"

# ---------------- Search/open ----------------
@retryable("open_search_page")
def open_search_page(driver, wait):
    driver.get(BASE_URL)
    wait.until(EC.presence_of_element_located((By.ID, "FirstName")))

@retryable("submit_search")
def submit_search(driver, wait, prefix: str) -> str:
    # make sure we are on the page
    open_search_page(driver, wait)

    # type prefix
    first_name = wait.until(EC.presence_of_element_located((By.ID, "FirstName")))
    first_name.clear()
    first_name.send_keys(prefix)

    # --- phase 1: normal click path ---
    wait_overlays_clear(driver, timeout=8)
    search_btn = wait.until(EC.element_to_be_clickable((By.ID, "btPublicNurseAideSearch")))
    robust_click(driver, search_btn)

    # interstitial continue (if present)
    try:
        cont = WebDriverWait(driver, WAIT_TIME).until(EC.element_to_be_clickable((By.ID, "btnContinue")))
        robust_click(driver, cont)
    except TimeoutException:
        pass

    try:
        first_name.send_keys(Keys.ENTER)
    except Exception:
        pass

    wait_overlays_clear(driver, timeout=8)
    outcome = result_poll(driver, total=WAIT_TIME, step=0.5)
    if outcome != "timeout":
        return outcome  # 'ok' or 'no_records'

    # --- phase 2: JS-trigger fallback ---
    try:
        driver.execute_script("try{ if(window.Public && Public.nurseAidesearch) Public.nurseAidesearch(); }catch(e){}")
    except Exception:
        pass

    try:
        cont = WebDriverWait(driver, 6).until(EC.element_to_be_clickable((By.ID, "btnContinue")))
        robust_click(driver, cont)
    except TimeoutException:
        pass

    wait_overlays_clear(driver, timeout=8)
    outcome = result_poll(driver, total=WAIT_TIME, step=0.5)
    if outcome != "timeout":
        return outcome

    # --- phase 3: full reload & resubmit ---
    dump_debug(driver, prefix, "submit_timeout_before_reload")
    driver.get(BASE_URL)

    first_name = WebDriverWait(driver, WAIT_TIME).until(EC.presence_of_element_located((By.ID, "FirstName")))
    first_name.clear()
    first_name.send_keys(prefix)
    wait_overlays_clear(driver, timeout=8)
    search_btn = WebDriverWait(driver, WAIT_TIME).until(EC.element_to_be_clickable((By.ID, "btPublicNurseAideSearch")))
    robust_click(driver, search_btn)
    try:
        cont = WebDriverWait(driver, 10).until(EC.element_to_be_clickable((By.ID, "btnContinue")))
        robust_click(driver, cont)
    except TimeoutException:
        pass
    try:
        first_name.send_keys(Keys.ENTER)
    except Exception:
        pass

    wait_overlays_clear(driver, timeout=8)
    outcome = result_poll(driver, total=WAIT_TIME, step=0.5)
    if outcome == "timeout":
        dump_debug(driver, prefix, "submit_timeout_after_reload")
        raise TimeoutException("submit_search timed out after reload")
    return outcome

def set_rows_per_page_safely(driver, wait, n=ROWS_PER_PAGE) -> bool:
    # A) Native <select>
    try:
        sel = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, ".k-pager-sizes select")))
        before = len(driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row"))
        Select(sel).select_by_value(str(n))
        wait.until(lambda d: len(d.find_elements(By.CSS_SELECTOR, "tr.k-master-row")) != before or "No items" in pager_info_text(d))
        return True
    except Exception:
        pass
    # B) Kendo dropdown path
    try:
        ddl = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, ".k-pager-sizes .k-dropdownlist, .k-pager-sizes .k-picker")))
        ddl.click()
        opt = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, f".k-animation-container .k-list [data-value='{n}']")))
        opt.click()
        wait.until(EC.presence_of_all_elements_located((By.CSS_SELECTOR, "tr.k-master-row")))
        return True
    except Exception:
        pass
    # C) JS force handled separately
    return False

def get_total_pages(driver, rows_per_page=ROWS_PER_PAGE) -> Tuple[Optional[int], Optional[int]]:
    txt = pager_info_text(driver)
    total = parse_total_items(txt)
    if total is None:
        return None, None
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
            if not click_next_page(driver, WebDriverWait(driver, WAIT_TIME)):
                return False
            current = get_current_page(driver) or (current + 1)
        return True
    except Exception:
        return False

def click_next_page(driver, wait) -> bool:
    try:
        next_btn = driver.find_element(By.CSS_SELECTOR, "a[aria-label='Go to the next page']")
        classes = next_btn.get_attribute("class").lower()
        if "k-state-disabled" in classes or "k-disabled" in classes:
            return False
        last_key = None
        rows = driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row")
        if rows:
            try:
                last_key = rows[-1].find_element(By.CSS_SELECTOR, "td[data-field='RegistryNumber']").text.strip()
            except:
                pass
        next_btn.click()
        def changed(d):
            new_rows = d.find_elements(By.CSS_SELECTOR, "tr.k-master-row")
            if not new_rows:
                return False
            try:
                key = new_rows[-1].find_element(By.CSS_SELECTOR, "td[data-field='RegistryNumber']").text.strip()
                return key != last_key
            except:
                return False
        WebDriverWait(driver, WAIT_TIME).until(changed)
        return True
    except Exception:
        return False

# -------- Virtualized-grid aware page scrape --------
def scrape_current_page(driver, prefix: str) -> List[Tuple[str, str, str]]:
    out: List[Tuple[str, str, str]] = []
    seen: set = set()

    # find scrollable grid content container if virtualization is enabled
    container = None
    for sel in [".k-grid-content", ".k-virtual-content", ".k-table-wrap"]:
        try:
            container = driver.find_element(By.CSS_SELECTOR, sel)
            break
        except Exception:
            continue

    def harvest() -> int:
        added = 0
        rows = driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row")
        for row in rows:
            try:
                reg = row.find_element(By.CSS_SELECTOR, "td[data-field='RegistryNumber']").text.strip()
                name = row.find_element(By.CSS_SELECTOR, "td[data-field='Name']").text.strip()
                if reg and reg not in seen:
                    seen.add(reg)
                    out.append((prefix, name, reg))
                    added += 1
            except Exception:
                continue
        return added

    # initial batch
    harvest()

    # if virtualized, scroll to load more rows until ~ROWS_PER_PAGE or stagnation
    if container:
        last_count = -1
        stagnation = 0
        for _ in range(60):  # enough to load ~200 rows
            driver.execute_script("arguments[0].scrollTop = arguments[0].scrollTop + arguments[0].clientHeight;", container)
            WebDriverWait(driver, WAIT_TIME).until(lambda d: len(d.find_elements(By.CSS_SELECTOR, "tr.k-master-row")) > 0)
            human_delay(0.3)
            harvest()
            if len(out) == last_count:
                stagnation += 1
            else:
                stagnation = 0
            last_count = len(out)
            if len(out) >= ROWS_PER_PAGE or stagnation >= 3:
                break
        try:
            driver.execute_script("arguments[0].scrollTop = 0;", container)
        except Exception:
            pass

    return out

def restart_driver_and_resume(prefix: str, target_page: int, ua: Optional[str], proxy: Optional[str]):
    driver = make_driver(ua, proxy)
    wait = WebDriverWait(driver, WAIT_TIME)
    status = submit_search(driver, wait, prefix)
    if status == "no_records":
        return driver, wait  # caller handles skip
    if not set_rows_per_page_safely(driver, wait, ROWS_PER_PAGE):
        force_page_size_via_js(driver, wait, ROWS_PER_PAGE)
    else:
        win = page_window_size_from_pager(driver)
        if win not in (ROWS_PER_PAGE, 0):
            force_page_size_via_js(driver, wait, ROWS_PER_PAGE)
    goto_page(driver, wait, target_page)
    return driver, wait

# ---------------- Driver factory ----------------
def _maybe_set_chrome_binary(opt: Options):
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    ]
    for p in candidates:
        if os.path.exists(p):
            opt.binary_location = p
            return

def _scan_wdm_chromedriver() -> Optional[str]:
    base = os.path.expanduser("~/.wdm/drivers/chromedriver")
    if not os.path.isdir(base):
        return None
    for root, _, files in os.walk(base):
        if "chromedriver" in files:
            path = os.path.join(root, "chromedriver")
            try:
                st = os.stat(path)
                if not (st.st_mode & 0o111):
                    os.chmod(path, st.st_mode | 0o111)
            except Exception:
                pass
            return path
    return None

def make_driver(user_agent: Optional[str] = None, proxy: Optional[str] = None) -> webdriver.Chrome:
    """Prefer Selenium Manager; fallback to any chromedriver found in ~/.wdm."""
    chrome_options = Options()
    chrome_options.add_argument("--headless")  # classic headless is steadier on macOS
    chrome_options.add_argument("--disable-gpu")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--window-size=1365,900")
    chrome_options.add_argument("--disable-blink-features=AutomationControlled")
    chrome_options.add_argument("--disable-infobars")
    chrome_options.add_argument("--lang=en-US,en")
    chrome_options.add_argument("--force-device-scale-factor=1")
    chrome_options.add_argument("--high-dpi-support=1")
    if user_agent:
        chrome_options.add_argument(f"--user-agent={user_agent}")
    if proxy:
        chrome_options.add_argument(f"--proxy-server={proxy}")

    _maybe_set_chrome_binary(chrome_options)
    time.sleep(random.uniform(0, STARTUP_STAGGER_MAX))

    last_err: Optional[Exception] = None

    # A) Selenium Manager (auto driver)
    for attempt in range(1, 5):
        try:
            drv = webdriver.Chrome(options=chrome_options)
            return drv
        except WebDriverException as e:
            last_err = e
            time.sleep(0.8 * attempt)

    # B) Fallback: any ~/.wdm chromedriver
    wdm_driver = _scan_wdm_chromedriver()
    if wdm_driver:
        for attempt in range(1, 4):
            try:
                svc = Service(wdm_driver)
                drv = webdriver.Chrome(service=svc, options=chrome_options)
                return drv
            except WebDriverException as e:
                last_err = e
                time.sleep(0.8 * attempt)

    raise WebDriverException(
        f"Failed to start ChromeDriver. Last error: {last_err}\n"
        f"Tips: ensure Chrome is installed; update Chrome; or install Selenium ≥4.11."
    )

def hard_stop_driver(driver):
    """Force-stop Chrome/ChromeDriver and prevent Selenium from re-stopping."""
    try:
        driver.quit()
    except Exception:
        pass
    try:
        svc = getattr(driver, "service", None)
        proc = getattr(svc, "process", None)
        if proc:
            try:
                proc.terminate(); proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill(); proc.wait(timeout=5)
                except Exception:
                    pass
        try: svc.process = None
        except Exception: pass
    except Exception:
        pass

# ---------------- Worker ----------------
@dataclass
class WorkerConfig:
    prefix: str
    out_dir: str
    ua: Optional[str]
    proxy: Optional[str]

def run_shard(cfg: WorkerConfig) -> Dict[str, int]:
    shard_csv = os.path.join(cfg.out_dir, f"ohio_{cfg.prefix}.csv")
    ensure_dir(cfg.out_dir)

    driver = make_driver(cfg.ua, cfg.proxy)
    wait = WebDriverWait(driver, WAIT_TIME)

    total_saved, pages_scraped, pages_since_restart = 0, 0, 0
    try:
        print(f"\n🔎 [{cfg.prefix}] starting (UA={'set' if cfg.ua else 'default'}, PROXY={'set' if cfg.proxy else 'none'})")
        status = submit_search(driver, wait, cfg.prefix)

        # Short-circuit if the global alert said "no records"
        if status == "no_records":
            print(f"⚠️ [{cfg.prefix}] no results (alert).")
            with open(shard_csv, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(["FirstLetter", "Name", "RegistryNumber"])
            return {"TotalRecords": 0, "PagesScraped": 0, "EstimatedTotalPages": 0}

        # Also handle pager "No items" just in case
        if "No items" in pager_info_text(driver):
            print(f"⚠️ [{cfg.prefix}] no results.")
            with open(shard_csv, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(["FirstLetter", "Name", "RegistryNumber"])
            return {"TotalRecords": 0, "PagesScraped": 0, "EstimatedTotalPages": 0}

        # Try to set page size via UI; verify; force via JS if needed
        ui_ok = set_rows_per_page_safely(driver, wait, ROWS_PER_PAGE)
        win = page_window_size_from_pager(driver)
        if not ui_ok or (win not in (ROWS_PER_PAGE, 0)):
            if force_page_size_via_js(driver, wait, ROWS_PER_PAGE):
                print(f"✅ [{cfg.prefix}] forced {ROWS_PER_PAGE}/page via JS")
            else:
                print(f"⚠️ [{cfg.prefix}] could not force rows/page; relying on virtual-scroll harvesting")

        total_items, total_pages = get_total_pages(driver, ROWS_PER_PAGE)
        if total_items is not None:
            print(f"📊 [{cfg.prefix}] {total_items} records ≈ {total_pages} pages")
        else:
            print(f"⚠️ [{cfg.prefix}] total unknown; will paginate until 'next' disabled")

        with open(shard_csv, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(["FirstLetter", "Name", "RegistryNumber"])

        while True:
            current_page = get_current_page(driver) or (pages_scraped + 1)

            try:
                _ = driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row")
            except InvalidSessionIdException:
                print(f"♻️ [{cfg.prefix}] Chrome died. Restarting & resuming page {current_page}…")
                hard_stop_driver(driver)
                driver, wait = restart_driver_and_resume(cfg.prefix, current_page, cfg.ua, cfg.proxy)

            page_rows = scrape_current_page(driver, cfg.prefix)
            if page_rows:
                with open(shard_csv, "a", newline="", encoding="utf-8") as f:
                    csv.writer(f).writerows(page_rows)
            total_saved += len(page_rows)
            pages_scraped += 1
            pages_since_restart += 1

            if total_pages and pages_scraped >= total_pages:
                break

            if pages_since_restart >= SOFT_RESTART_EVERY:
                target = (get_current_page(driver) or current_page) + 1
                print(f"🧼 [{cfg.prefix}] soft restart at page {target-1} → resume {target}")
                hard_stop_driver(driver)
                driver, wait = restart_driver_and_resume(cfg.prefix, target, cfg.ua, cfg.proxy)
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

# ---- Top-level for pools ----
def run_and_mark(cfg: WorkerConfig, summary_csv: str, checkpoint_path: str) -> int:
    stats = run_shard(cfg)
    append_summary(cfg.prefix, stats, summary_csv)
    save_line(checkpoint_path, cfg.prefix)
    return stats.get("TotalRecords", 0)

# ---------------- Sharding ----------------
def build_prefixes(args) -> List[str]:
    if args.prefixes:
        return args.prefixes
    if args.letter:
        depth = args.shard_depth
        if depth == 1:
            return [args.letter.upper()]
        tails = [""]
        for _ in range(depth - 1):
            tails = [p + c for p in tails for c in string.ascii_lowercase]
        return [args.letter.upper() + t for t in tails]
    return [chr(65 + i) for i in range(26)]

def filter_resume(prefixes: List[str], checkpoint: str) -> List[str]:
    done = set(load_lines(checkpoint))
    return [p for p in prefixes if p not in done]

def load_pool(file_path: Optional[str]) -> List[str]:
    if not file_path:
        return []
    return load_lines(file_path)

def pick_from_pool(pool: List[str]) -> Optional[str]:
    return random.choice(pool) if pool else None

# ---------------- Merge & Export ----------------
def merge_shard_csvs(out_dir: str, merged_csv: str):
    files = sorted(glob.glob(os.path.join(out_dir, "ohio_*.csv")))
    seen = set()
    total = 0
    with open(merged_csv, "w", newline="", encoding="utf-8") as out_f:
        writer = csv.writer(out_f)
        writer.writerow(["FirstLetter", "Name", "RegistryNumber"])
        for fp in files:
            with open(fp, newline="", encoding="utf-8") as f:
                r = csv.DictReader(f)
                for row in r:
                    reg = (row.get("RegistryNumber") or "").strip()
                    if not reg or reg in seen:
                        continue
                    seen.add(reg)
                    writer.writerow([row.get("FirstLetter",""), row.get("Name",""), reg])
                    total += 1
    print(f"🧩 Merged {len(files)} shard files → {merged_csv} ({total} unique records)")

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
        if not exists:
            w.writeheader()
        w.writerow({
            "Letter": prefix,
            "TotalRecords": stats.get("TotalRecords", 0),
            "PagesScraped": stats.get("PagesScraped", 0),
            "EstimatedTotalPages": stats.get("EstimatedTotalPages", "Unknown")
        })

# ---------------- Orchestration ----------------
def main():
    parser = argparse.ArgumentParser(description="Ohio Nurse Aide scraper with sharding, parallelism, UA/proxy rotation, and Excel export.")
    subset = parser.add_mutually_exclusive_group()
    subset.add_argument("--letter", help="Single starting letter A–Z (combine with --shard-depth).")
    subset.add_argument("--prefixes", nargs="*", help="Explicit prefixes to scrape (e.g., A M Aa Ab).")
    parser.add_argument("--shard-depth", type=int, default=1, help="If --letter: 1='A', 2='Aa..Az', 3='Aaa..Azz', etc.")
    parser.add_argument("--parallel", type=int, default=1, help="Degree of parallelism.")
    parser.add_argument("--resume", action="store_true", help=f"Skip shards present in checkpoint ({CHECKPOINT}).")
    parser.add_argument("--out-dir", default=OUT_DIR, help="Directory for per-shard CSVs.")
    parser.add_argument("--merged-csv", default=MERGED_CSV, help="Path for merged CSV output.")
    parser.add_argument("--summary-csv", default=SUMMARY_CSV, help="Path for per-shard summary CSV.")
    parser.add_argument("--excel-out", default=EXCEL_OUT, help="Excel file path (one sheet per prefix).")
    parser.add_argument("--ua-pool", help="File with one User-Agent per line (rotated per shard).")
    parser.add_argument("--proxy-pool", help="File with one proxy per line (http://user:pass@ip:port).")
    parser.add_argument("--pool", choices=["threads","processes"],
                        default=("threads" if platform.system() == "Darwin" else "processes"),
                        help="Execution pool type (threads recommended on macOS).")
    args = parser.parse_args()

    ensure_dir(args.out_dir)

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
                         proxy=pick_from_pool(proxies))
            for pfx in prefixes]

    total = 0
    if args.parallel > 1:
        if args.pool == "threads":
            from multiprocessing.dummy import Pool as ThreadPool
            with ThreadPool(processes=args.parallel) as pool:
                results = pool.starmap(run_and_mark, [(cfg, args.summary_csv, CHECKPOINT) for cfg in work])
        else:
            from multiprocessing import get_context
            ctx = get_context("spawn")  # safe for macOS/Py3.13
            with ctx.Pool(processes=args.parallel) as pool:
                results = pool.starmap(run_and_mark, [(cfg, args.summary_csv, CHECKPOINT) for cfg in work])
        total = sum(results)
        print(f"\n✅ Parallel scrape done. Shards: {len(results)}, Records: {total}")
    else:
        for cfg in work:
            total += run_and_mark(cfg, args.summary_csv, CHECKPOINT)
        print(f"\n✅ Serial scrape done. Shards: {len(work)}, Records: {total}")

    merge_shard_csvs(args.out_dir, args.merged_csv)
    export_excel_per_prefix(args.merged_csv, args.excel_out)
    print("🎉 All done.")

if __name__ == "__main__":
    main()
