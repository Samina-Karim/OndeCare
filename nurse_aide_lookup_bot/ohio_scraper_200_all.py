#!/usr/bin/env python3
# -*- coding: utf-8 -*-

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Ohio Nurse Aide Registry scraper (full, robust, details-enabled)

Features
- Sharding (A -> Aa..Az -> Aaa..Azz)
- Parallel workers (threads default on macOS) with UA/proxy rotation
- 200/page forcing via UI, then Kendo dropdown, then JS fallback
- Virtual-scroll fallback harvesting when 200/page can’t be forced
- Robust “Details” extraction:
    * No stale WebElement refs (always re-find via JS/XPath)
    * Retries w/ backoff; positive detect of details and list views
    * Errors logged to errors.log for later retry
- Graceful stop: create a file ".STOP_OHIO" or press Ctrl+C once
- Resume by checkpoint (per-prefix)
- Per-shard CSVs (include DetailsJSON), merged CSV, optional Excel
"""

import os, sys, csv, math, time, random, argparse, glob, string, re, json, signal, platform
from dataclasses import dataclass
from typing import List, Tuple, Optional, Dict

# ---------- Optional Excel export ----------
try:
    import pandas as pd
    HAS_PANDAS = True
except Exception:
    HAS_PANDAS = False

# ---------- Selenium ----------
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait, Select
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    TimeoutException, StaleElementReferenceException, NoSuchElementException,
    InvalidSessionIdException, WebDriverException, JavascriptException,
    ElementClickInterceptedException
)

# ---------- Silence Selenium Service teardown timeouts (monkey-patch) ----------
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

# ---------- Config ----------
BASE_URL = "https://nurseaideregistry.odh.ohio.gov/Public/PublicNurseAideSearch"
WAIT_TIME = 30
ROWS_PER_PAGE = 200
MIN_DELAY, MAX_DELAY = 0.9, 2.0
MAX_RETRIES = 4
SOFT_RESTART_EVERY = 250   # pages
STARTUP_STAGGER_MAX = 1.2  # seconds
STOP_FILE = ".STOP_OHIO"

OUT_DIR = "out"
MERGED_CSV = "ohio_registry_numbers.csv"
SUMMARY_CSV = "ohio_letter_summary.csv"
CHECKPOINT = "ohio_finished_shards.txt"
EXCEL_OUT = "ohio_results.xlsx"
ERROR_LOG = "errors.log"
SAVE_DETAILS_HTML = False   # set True to archive HTML per-details

# Fast mode (can be toggled via CLI)
FAST_MODE_DEFAULT = False
VIRTUAL_SCROLL_MAX_SWEEPS_FAST = 20
VIRTUAL_SCROLL_MAX_SWEEPS_SLOW = 200

# ---------- Utils ----------
def human_delay(base=None):
    time.sleep(base if base else random.uniform(MIN_DELAY, MAX_DELAY))

def ensure_dir(path: str):
    os.makedirs(path, exist_ok=True)

def load_lines(path: str) -> List[str]:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [ln.strip() for ln in f if ln.strip()]

def save_line(path: str, text: str):
    with open(path, "a", encoding="utf-8") as f:
        f.write(text + "\n")

def should_stop(path: str = STOP_FILE) -> bool:
    return os.path.exists(path)

def sanitize_sheet_name(name: str) -> str:
    bad = '[]:*?/\\'
    out = ''.join(c for c in name if c not in bad)
    return out[:31] if out else "Sheet"

def log_error(prefix: str, reg: str, where: str, err: Exception, path: str = ERROR_LOG):
    try:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{prefix}\t{reg}\t{where}\t{type(err).__name__}\t{str(err).strip()}\n"
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass

def retryable(name):
    def deco(fn):
        def wrap(*args, **kwargs):
            delay = 0.8
            for attempt in range(1, MAX_RETRIES + 1):
                try:
                    return fn(*args, **kwargs)
                except (TimeoutException, StaleElementReferenceException, NoSuchElementException, ElementClickInterceptedException) as e:
                    if attempt == MAX_RETRIES:
                        print(f"❌ {name} failed after {attempt} attempts: {e}")
                        raise
                    print(f"↻ Retry {name} ({attempt}/{MAX_RETRIES})")
                    time.sleep(delay); delay *= 1.7
        return wrap
    return deco

# ---------- Driver ----------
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
    chrome_options = Options()
    chrome_options.add_argument("--headless=new")  # new headless is OK here
    chrome_options.add_argument("--disable-gpu")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--window-size=1400,980")
    chrome_options.add_argument("--disable-blink-features=AutomationControlled")
    chrome_options.add_argument("--disable-infobars")
    chrome_options.add_argument("--lang=en-US,en")
    chrome_options.add_argument("--enable-javascript")
    if user_agent:
        chrome_options.add_argument(f"--user-agent={user_agent}")
    if proxy:
        chrome_options.add_argument(f"--proxy-server={proxy}")

    _maybe_set_chrome_binary(chrome_options)
    time.sleep(random.uniform(0, STARTUP_STAGGER_MAX))

    last_err = None
    # Selenium Manager path
    for attempt in range(1, 4):
        try:
            drv = webdriver.Chrome(options=chrome_options)
            return drv
        except WebDriverException as e:
            last_err = e
            time.sleep(0.5 * attempt)

    # Fallback to any driver in ~/.wdm
    p = _scan_wdm_chromedriver()
    if p:
        for attempt in range(1, 3):
            try:
                svc = Service(p)
                drv = webdriver.Chrome(service=svc, options=chrome_options)
                return drv
            except WebDriverException as e:
                last_err = e
                time.sleep(0.6 * attempt)

    raise WebDriverException(f"Failed to start ChromeDriver. Last error: {last_err}")

def hard_stop_driver(driver):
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

# ---------- Kendo helpers ----------
def pager_info_text(driver) -> str:
    try:
        return driver.find_element(By.CSS_SELECTOR, "span.k-pager-info.k-label").text
    except Exception:
        return ""

def parse_total_items(text: str) -> Optional[int]:
    m = re.search(r"of\s+([\d,]+)\s+items", text or "", flags=re.I)
    if not m:
        return None
    try:
        return int(m.group(1).replace(",", ""))
    except Exception:
        return None

def wait_overlays_clear(driver, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        try:
            overlays = driver.find_elements(By.CSS_SELECTOR, ".k-overlay")
            if not overlays or all(o.value_of_css_property("display") in ("none", "") for o in overlays):
                return True
        except Exception:
            pass
        time.sleep(0.1)
    return False

def get_grid_container(driver):
    # common virtualized container for Kendo grids
    try:
        return driver.find_element(By.CSS_SELECTOR, ".k-grid-content, .k-virtual-content, div[data-role='grid'] .k-grid-content")
    except Exception:
        return None

def force_page_size_via_js(driver, n=ROWS_PER_PAGE) -> bool:
    """
    Safer JS selector: avoid calling functions on data; just select by visible text or value.
    """
    script = r"""
    try {
        var container = document.querySelector('.k-pager-sizes');
        if(!container) return false;
        var sel = container.querySelector('select');
        if (sel) {
            var found = false;
            for (var i=0;i<sel.options.length;i++){
                if (sel.options[i].value == String(arguments[0]) || sel.options[i].text == String(arguments[0])) {
                    sel.selectedIndex = i;
                    sel.dispatchEvent(new Event('change', {bubbles:true}));
                    found = true;
                    break;
                }
            }
            return found;
        }
        // Try clicking dropdown item
        var dd = container.querySelector('.k-dropdownlist, .k-picker, [data-role="dropdownlist"]');
        if (dd && dd.click) {
            dd.click();
        }
        var list = document.querySelector('.k-animation-container .k-list, .k-popup .k-list');
        if(!list) return false;
        var items = list.querySelectorAll('.k-item, [data-value]');
        for (var j=0;j<items.length;j++){
            var el = items[j];
            var val = (el.getAttribute('data-value')||'').trim();
            var txt = (el.innerText||el.textContent||'').trim();
            if (val === String(arguments[0]) || txt === String(arguments[0])) {
                el.click();
                return true;
            }
        }
        return false;
    } catch(e) { return false; }
    """
    try:
        ok = bool(driver.execute_script(script, n))
    except JavascriptException:
        ok = False
    if ok:
        try:
            WebDriverWait(driver, WAIT_TIME).until(EC.presence_of_all_elements_located((By.CSS_SELECTOR, "tr.k-master-row")))
        except Exception:
            pass
    return ok

def set_rows_per_page_safely(driver, wait, n=ROWS_PER_PAGE) -> bool:
    # Native select
    try:
        sel = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, ".k-pager-sizes select")))
        before = len(driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row"))
        Select(sel).select_by_value(str(n))
        wait.until(lambda d: len(d.find_elements(By.CSS_SELECTOR, "tr.k-master-row")) != before or "No items" in pager_info_text(d))
        return True
    except Exception:
        pass
    # Kendo dropdown
    try:
        ddl = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, ".k-pager-sizes .k-dropdownlist, .k-pager-sizes .k-picker, .k-pager-sizes [data-role='dropdownlist']")))
        ddl.click()
        opt = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, f".k-animation-container .k-list [data-value='{n}'], .k-animation-container .k-item:contains('{n}')")))
        opt.click()
        wait.until(EC.presence_of_all_elements_located((By.CSS_SELECTOR, "tr.k-master-row")))
        return True
    except Exception:
        pass
    # JS fallback
    return force_page_size_via_js(driver, n)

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

def click_next_page(driver, wait) -> bool:
    try:
        next_btn = driver.find_element(By.CSS_SELECTOR, "a[aria-label='Go to the next page']")
        cls = (next_btn.get_attribute("class") or "").lower()
        if "k-state-disabled" in cls or "k-disabled" in cls:
            return False
        # remember last row key to detect change
        last_key = None
        rows = driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row")
        if rows:
            try:
                last_key = rows[-1].find_element(By.CSS_SELECTOR, "td[data-field='RegistryNumber']").text.strip()
            except Exception:
                pass
        next_btn.click()

        def changed(d):
            new_rows = d.find_elements(By.CSS_SELECTOR, "tr.k-master-row")
            if not new_rows:
                return False
            try:
                key = new_rows[-1].find_element(By.CSS_SELECTOR, "td[data-field='RegistryNumber']").text.strip()
                return key != last_key
            except Exception:
                return False

        WebDriverWait(driver, WAIT_TIME).until(changed)
        return True
    except Exception:
        return False

def goto_page(driver, wait, page_no: int) -> bool:
    # try input box
    try:
        inp = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, ".k-pager-input input")))
        inp.clear(); inp.send_keys(str(page_no)); inp.send_keys(Keys.ENTER)
        wait.until(EC.presence_of_all_elements_located((By.CSS_SELECTOR, "tr.k-master-row")))
        return True
    except Exception:
        pass
    # try clicking a number
    try:
        nums = driver.find_elements(By.CSS_SELECTOR, ".k-pager-numbers a[aria-label]")
        for a in nums:
            if a.text.strip() == str(page_no):
                a.click()
                WebDriverWait(driver, WAIT_TIME).until(EC.presence_of_all_elements_located((By.CSS_SELECTOR, "tr.k-master-row")))
                return True
    except Exception:
        pass
    # fallback: next repeatedly
    try:
        current = get_current_page(driver) or 1
        while current < page_no:
            if not click_next_page(driver, WebDriverWait(driver, WAIT_TIME)):
                return False
            current = get_current_page(driver) or (current + 1)
        return True
    except Exception:
        return False

# ---------- Search & Alerts ----------
@retryable("open_search_page")
def open_search_page(driver, wait):
    driver.get(BASE_URL)
    wait.until(EC.presence_of_element_located((By.ID, "FirstName")))

def handle_global_alert(driver, timeout=10) -> bool:
    """
    Close the 'There are no records...' window or any global alert if present.
    Returns True if an alert was found and handled.
    """
    end = time.time() + timeout
    found_any = False
    while time.time() < end:
        try:
            alert = driver.find_element(By.ID, "globalAlertWindow")
            if alert.is_displayed():
                found_any = True
                # Click OK if present
                try:
                    ok = driver.find_element(By.ID, "btnOk")
                    ok.click()
                    time.sleep(0.2)
                except Exception:
                    pass
                # try generic close
                try:
                    driver.execute_script("try{ GlobalAlertDialogClose('Ok',''); }catch(e){}")
                except Exception:
                    pass
                # wait until not visible
                time.sleep(0.2)
                break
        except Exception:
            pass
        time.sleep(0.1)
    return found_any

@retryable("submit_search")
def submit_search(driver, wait, prefix: str, fast_mode: bool = False):
    first_name = wait.until(EC.presence_of_element_located((By.ID, "FirstName")))
    first_name.clear()
    first_name.send_keys(prefix)
    wait.until(EC.element_to_be_clickable((By.ID, "btPublicNurseAideSearch"))).click()

    # consent/continue?
    try:
        wait.until(EC.element_to_be_clickable((By.ID, "btnContinue"))).click()
    except TimeoutException:
        pass

    # If "No records" alert pops, handle and return special marker
    if handle_global_alert(driver, timeout=3):
        # Confirm that grid has no rows
        try:
            rows = driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row")
            if not rows:
                return "no_records"
        except Exception:
            return "no_records"

    # Wait for rows or pager text
    wait.until(lambda d: d.find_elements(By.CSS_SELECTOR, "tr.k-master-row") or "No items" in pager_info_text(d))
    return "ok"

def safe_submit_search(driver, wait, prefix: str, fast_mode: bool = False):
    try:
        return submit_search(driver, wait, prefix, fast_mode)
    except TimeoutException:
        return None

# ---------- Row scraping ----------
def scrape_current_page_basic(driver, prefix: str) -> List[Tuple[str, str, str]]:
    out = []
    for row in driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row"):
        try:
            reg = row.find_element(By.CSS_SELECTOR, "td[data-field='RegistryNumber']").text.strip()
            name = row.find_element(By.CSS_SELECTOR, "td[data-field='Name']").text.strip()
            if reg:
                out.append((prefix, name, reg))
        except Exception:
            continue
    return out

# ---------- Details helpers ----------
def click_details_for_reg(driver, reg: str, tries: int = 8) -> bool:
    """
    Click the Details link for a given RegistryNumber using JS each time,
    so we never hold stale WebElement references. Scroll the virtualized
    grid up/down between tries.
    """
    def js_click_once(rn: str) -> bool:
        script = r"""
        var rn = arguments[0];
        try {
            var xp = "//tr[contains(@class,'k-master-row')][td[@data-field='RegistryNumber' and normalize-space(text())='"+rn+"']]//a[contains(@class,'k-grid-Details')]";
            var res = document.evaluate(xp, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue;
            if (res) { res.click(); return true; }
        } catch (e) {}
        return false;
        """
        try:
            return bool(driver.execute_script(script, rn))
        except Exception:
            return False

    container = get_grid_container(driver)
    for attempt in range(1, tries + 1):
        if js_click_once(reg):
            return True

        # Sweep the virtualized container and retry
        try:
            container = get_grid_container(driver)
            if container:
                for _ in range(5):
                    driver.execute_script("arguments[0].scrollTop = arguments[0].scrollTop + arguments[0].clientHeight;", container)
                    time.sleep(0.08)
                    if js_click_once(reg):
                        return True
                # reset to top and micro-scan
                driver.execute_script("arguments[0].scrollTop = 0;", container)
                for _ in range(20):
                    if js_click_once(reg):
                        return True
                    driver.execute_script("arguments[0].scrollTop = arguments[0].scrollTop + 200;", container)
                    time.sleep(0.05)
        except StaleElementReferenceException:
            pass

        time.sleep(0.12 * attempt)
    return False

def show_list_results(driver, wait_timeout=WAIT_TIME) -> bool:
    """
    Return from the details view to the list view. Use both the JS API and the button.
    Positively confirm that grid rows re-appear.
    """
    try:
        driver.execute_script("try{ if(window.Public && Public.nurseAideShowListResults) Public.nurseAideShowListResults(); }catch(e){}")
    except Exception:
        pass
    try:
        driver.execute_script("""
            var b=document.getElementById('btNurseAideShowListResults');
            if(b){ b.click(); }
        """)
    except Exception:
        pass

    end = time.time() + wait_timeout
    while time.time() < end:
        _ = handle_global_alert(driver, timeout=0)
        try:
            rows = driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row")
            if rows:
                return True
        except Exception:
            pass
        time.sleep(0.2)
    return False

def parse_details_page(driver) -> Dict[str, str]:
    """
    Generic details parser:
    - Attempts to collect all key:value fields from common row/label structures.
    - Returns a flat dict. Unknown labels are kept verbatim.
    """
    data: Dict[str, str] = {}
    # 1) Field labels as table rows
    try:
        rows = driver.find_elements(By.CSS_SELECTOR, "table tr")
        for tr in rows:
            try:
                tds = tr.find_elements(By.TAG_NAME, "td")
                if len(tds) == 2:
                    key = (tds[0].text or "").strip().strip(":")
                    val = (tds[1].text or "").strip()
                    if key:
                        data[key] = val
            except Exception:
                continue
    except Exception:
        pass
    # 2) dt/dd pairs
    try:
        dts = driver.find_elements(By.CSS_SELECTOR, "dt")
        for dt in dts:
            try:
                key = (dt.text or "").strip().strip(":")
                dd = dt.find_element(By.XPATH, "following-sibling::dd[1]")
                val = (dd.text or "").strip()
                if key:
                    data[key] = val
            except Exception:
                continue
    except Exception:
        pass
    # 3) Generic labels + inputs/text
    try:
        labels = driver.find_elements(By.CSS_SELECTOR, "label")
        for lb in labels:
            try:
                key = (lb.text or "").strip().strip(":")
                if not key: 
                    continue
                # find nearest value sibling
                val = ""
                # try next sibling text
                try:
                    sib = lb.find_element(By.XPATH, "following-sibling::*[1]")
                    val = (sib.text or "").strip()
                except Exception:
                    pass
                if not val:
                    # try input value
                    for attr in ("value", "innerText", "textContent"):
                        try:
                            v = lb.get_attribute(attr)
                            if v:
                                val = v.strip()
                                break
                        except Exception:
                            pass
                if val:
                    data.setdefault(key, val)
            except Exception:
                continue
    except Exception:
        pass

    # minimal normalization of common fields
    # (leave keys as-is to preserve exact site labels)
    return data

def save_details_html(prefix: str, reg: str, html: str, folder="details_html"):
    if not SAVE_DETAILS_HTML:
        return
    ensure_dir(folder)
    safe_reg = re.sub(r"[^0-9A-Za-z_-]", "_", reg)
    fp = os.path.join(folder, f"{prefix}_{safe_reg}.html")
    with open(fp, "w", encoding="utf-8") as f:
        f.write(html)

def open_and_extract_details_by_reg(driver, reg: str, prefix: str) -> Dict[str, str]:
    """
    Fully robust details open -> parse -> return to list.
    Retries on stale/overlay/timeouts by re-finding elements every time.
    """
    expected_page = get_current_page(driver)

    for attempt in range(1, 6):
        # Ensure grid visible before click
        try:
            WebDriverWait(driver, WAIT_TIME).until(
                EC.presence_of_all_elements_located((By.CSS_SELECTOR, "tr.k-master-row"))
            )
        except Exception:
            pass

        if not click_details_for_reg(driver, reg):
            # Not visible in this virtual window; treat as not-found in this pass
            if attempt == 1:
                return {}

        wait_overlays_clear(driver, timeout=8)
        time.sleep(0.12)

        # Detect details view
        try:
            WebDriverWait(driver, WAIT_TIME).until(
                EC.presence_of_element_located(
                    (By.CSS_SELECTOR, "#btNurseAideShowListResults, #publicNurseAide, fieldset#publicNurseAide")
                )
            )
        except TimeoutException as e:
            log_error(prefix, reg, "open_details_wait", e)
            continue

        # Parse details
        details: Dict[str, str] = {}
        try:
            details = parse_details_page(driver)
        except StaleElementReferenceException as e:
            log_error(prefix, reg, "parse_details_stale", e)
            details = {}

        # Optional: archive HTML
        try:
            save_details_html(prefix, reg, driver.page_source)
        except Exception:
            pass

        # Return to list view
        ok_list = show_list_results(driver)
        if not ok_list:
            try:
                driver.execute_script("try{ if(window.Public && Public.nurseAideShowListResults) Public.nurseAideShowListResults(); }catch(e){}")
            except Exception:
                pass
            time.sleep(0.4)
            ok_list = bool(driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row"))

        # If we didn’t get back to list, try to restore page
        if not ok_list and expected_page:
            try:
                wait = WebDriverWait(driver, WAIT_TIME)
                # Assume we’re still on search view; go back to page
                if expected_page:
                    goto_page(driver, wait, expected_page)
            except Exception as e:
                log_error(prefix, reg, "restore_after_details", e)

        # Ensure we’re on intended page
        if expected_page:
            try:
                cur = get_current_page(driver)
                if cur and expected_page != cur:
                    goto_page(driver, WebDriverWait(driver, WAIT_TIME), expected_page)
            except Exception:
                pass

        return details

    # Failed all attempts
    return {}

# ---------- Worker ----------
@dataclass
class WorkerConfig:
    prefix: str
    out_dir: str
    ua: Optional[str]
    proxy: Optional[str]
    fast: bool

def run_shard(cfg: WorkerConfig) -> Dict[str, int]:
    if should_stop():
        print(f"🛑 [{cfg.prefix}] stop requested before start; skipping.")
        return {"TotalRecords": 0, "PagesScraped": 0, "EstimatedTotalPages": 0}

    shard_csv = os.path.join(cfg.out_dir, f"ohio_{cfg.prefix}.csv")
    ensure_dir(cfg.out_dir)

    driver = make_driver(cfg.ua, cfg.proxy)
    wait = WebDriverWait(driver, WAIT_TIME)

    total_saved, pages_scraped, pages_since_restart = 0, 0, 0

    try:
        print(f"\n🔎 [{cfg.prefix}] starting (UA={'default' if not cfg.ua else 'set'}, PROXY={'none' if not cfg.proxy else 'set'})")
        if cfg.fast:
            print(f"⚡ [{cfg.prefix}] fast mode: skipping page-size forcing; using quick virtual-scroll harvesting")

        open_search_page(driver, wait)
        status = safe_submit_search(driver, wait, cfg.prefix, cfg.fast)

        if status == "no_records":
            print(f"⚠️ [{cfg.prefix}] no results.")
            with open(shard_csv, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(["FirstLetter", "Name", "RegistryNumber", "DetailsJSON"])
            return {"TotalRecords": 0, "PagesScraped": 0, "EstimatedTotalPages": 0}
        if status is None:
            raise TimeoutException("submit_search timed out after reload")

        # Try to force 200/page (unless fast)
        if not cfg.fast:
            if set_rows_per_page_safely(driver, wait, ROWS_PER_PAGE):
                print(f"✅ [{cfg.prefix}] set {ROWS_PER_PAGE}/page")
            else:
                print(f"⚠️ [{cfg.prefix}] could not force rows/page; relying on virtual-scroll harvesting")
        else:
            print(f"⚠️ [{cfg.prefix}] skipping rows/page change due to fast mode")

        total_items, total_pages = get_total_pages(driver, ROWS_PER_PAGE if not cfg.fast else 20)
        if total_items is not None:
            approx_pages = total_pages
            print(f"📊 [{cfg.prefix}] {total_items} records ≈ {approx_pages} pages")
        else:
            print(f"⚠️ [{cfg.prefix}] total unknown; will paginate until 'next' disabled")

        # Prepare CSV with DetailsJSON column
        with open(shard_csv, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["FirstLetter", "Name", "RegistryNumber", "DetailsJSON"])

        # Main pagination loop
        max_sweeps = VIRTUAL_SCROLL_MAX_SWEEPS_FAST if cfg.fast else VIRTUAL_SCROLL_MAX_SWEEPS_SLOW

        while True:
            if should_stop():
                print(f"🛑 [{cfg.prefix}] stop requested; finishing current page then exiting.")
                # (We will break after saving this page)
            current_page = get_current_page(driver) or (pages_scraped + 1)

            # Collect list rows on this rendered page
            page_rows = scrape_current_page_basic(driver, cfg.prefix)

            # If virtualization hides rows and we’re not at 200/page, do a sweep to load more
            if (cfg.fast or not total_pages) and len(page_rows) < 150:
                cont = get_grid_container(driver)
                if cont:
                    seen_regs = set(r[2] for r in page_rows)
                    for _ in range(max_sweeps):
                        driver.execute_script("arguments[0].scrollTop = arguments[0].scrollTop + arguments[0].clientHeight;", cont)
                        time.sleep(0.04)
                        more = scrape_current_page_basic(driver, cfg.prefix)
                        for rec in more:
                            if rec[2] not in seen_regs:
                                page_rows.append(rec)
                                seen_regs.add(rec[2])

            # For each record on the page, open details, parse, return to list, write row
            appended = 0
            for (_prefix, name, reg) in page_rows:
                if should_stop():
                    break
                details = {}
                try:
                    details = open_and_extract_details_by_reg(driver, reg, cfg.prefix)
                except Exception as e:
                    print(f"⚠️ [{cfg.prefix}] details failed for {reg}: {e}")
                    log_error(cfg.prefix, reg, "open_and_extract_details_by_reg", e)
                    details = {}

                # Write the row with DetailsJSON
                with open(shard_csv, "a", newline="", encoding="utf-8") as f:
                    writer = csv.writer(f)
                    writer.writerow([cfg.prefix, name, reg, json.dumps(details, ensure_ascii=False)])

                total_saved += 1
                appended += 1

            pages_scraped += 1
            pages_since_restart += 1

            if should_stop():
                break

            if total_pages and pages_scraped >= total_pages:
                break

            if pages_since_restart >= SOFT_RESTART_EVERY:
                target = (get_current_page(driver) or current_page) + 1
                print(f"🧼 [{cfg.prefix}] soft restart at page {target-1} → resume {target}")
                hard_stop_driver(driver)
                driver = make_driver(cfg.ua, cfg.proxy)
                wait = WebDriverWait(driver, WAIT_TIME)
                open_search_page(driver, wait)
                status = safe_submit_search(driver, wait, cfg.prefix, cfg.fast)
                if status != "no_records" and status is not None:
                    if not cfg.fast:
                        set_rows_per_page_safely(driver, wait, ROWS_PER_PAGE)
                    goto_page(driver, wait, target)
                pages_since_restart = 0
                continue

            if not click_next_page(driver, wait):
                # try pager input to jump one forward
                cur = get_current_page(driver) or 1
                if not goto_page(driver, wait, cur + 1):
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

def run_and_mark(cfg: WorkerConfig, summary_csv: str, checkpoint_path: str) -> int:
    stats = run_shard(cfg)
    append_summary(cfg.prefix, stats, summary_csv)
    save_line(checkpoint_path, cfg.prefix)
    return stats.get("TotalRecords", 0)

# ---------- Sharding ----------
def build_prefixes(args) -> List[str]:
    if args.prefixes:
        return [p.strip() for p in args.prefixes if p.strip()]
    if args.letter:
        depth = args.shard_depth
        base = args.letter.upper()[0]
        if depth == 1:
            return [base]
        tails = [""]
        for _ in range(depth - 1):
            tails = [p + c for p in tails for c in string.ascii_lowercase]
        return [base + t for t in tails]
    # default: A..Z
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

# ---------- Merge & Export ----------
def merge_shard_csvs(out_dir: str, merged_csv: str):
    files = sorted(glob.glob(os.path.join(out_dir, "ohio_*.csv")))
    seen = set()
    total = 0
    with open(merged_csv, "w", newline="", encoding="utf-8") as out_f:
        writer = csv.writer(out_f)
        writer.writerow(["FirstLetter", "Name", "RegistryNumber", "DetailsJSON"])
        for fp in files:
            with open(fp, newline="", encoding="utf-8") as f:
                r = csv.DictReader(f)
                for row in r:
                    reg = (row.get("RegistryNumber") or "").strip()
                    if not reg or reg in seen:
                        continue
                    seen.add(reg)
                    writer.writerow([
                        row.get("FirstLetter",""),
                        row.get("Name",""),
                        reg,
                        row.get("DetailsJSON","{}")
                    ])
                    total += 1
    print(f"🧩 Merged {len(files)} shard files → {merged_csv} ({total} unique records)")

def export_excel_per_prefix(merged_csv: str, excel_out: str):
    if not HAS_PANDAS:
        print("ℹ️ Pandas not installed; skipping Excel export.")
        return
    try:
        # Preserve IDs exactly as text; disable low_memory warnings
        df = pd.read_csv(merged_csv, dtype={"RegistryNumber": "string"}, low_memory=False)
    except Exception:
        df = pd.read_csv(merged_csv, low_memory=False)
        # Best effort: coerce to string without losing formatting
        df["RegistryNumber"] = df["RegistryNumber"].astype(str)
    with pd.ExcelWriter(excel_out, engine="xlsxwriter") as xw:
        for prefix, g in df.groupby("FirstLetter"):
            sheet = sanitize_sheet_name(str(prefix))
            g.to_excel(xw, index=False, sheet_name=sheet)
    print(f"📗 Excel written with engine 'xlsxwriter': {excel_out}")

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

# ---------- Orchestration ----------
def main():
    parser = argparse.ArgumentParser(
        description="Ohio Nurse Aide scraper with sharding, parallelism, robust details extraction, UA/proxy rotation, resume, and Excel export."
    )
    subset = parser.add_mutually_exclusive_group()
    subset.add_argument("--letter", help="Single starting letter A–Z (combine with --shard-depth).")
    subset.add_argument("--prefixes", nargs="*", help="Explicit prefixes to scrape (e.g., A M Aa Ab Aaa).")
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
    parser.add_argument("--fast", action="store_true", default=FAST_MODE_DEFAULT,
                        help="Fast mode: skip forcing 200/page; use quick virtual scroll. Risk of missing rows on huge result sets.")
    parser.add_argument("--clear-stop", action="store_true", help=f"Remove {STOP_FILE} before starting.")
    args = parser.parse_args()

    if args.clear_stop and os.path.exists(STOP_FILE):
        try: os.remove(STOP_FILE)
        except Exception: pass

    print("ℹ️ To stop early: press Ctrl+C once (graceful) or create '.STOP_OHIO'. Press Ctrl+C twice to force exit.")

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
                         proxy=pick_from_pool(proxies),
                         fast=args.fast)
            for pfx in prefixes]

    # Graceful Ctrl+C: create STOP_FILE so workers exit after current page/record
    def _sigint(sig, frame):
        if not os.path.exists(STOP_FILE):
            try:
                with open(STOP_FILE, "w") as f: f.write("stop\n")
                print("\n🛑 Stop requested. Workers will finish current record/page and exit.")
            except Exception:
                pass
        else:
            print("\n⛔ Force exit (second Ctrl+C).")
            raise KeyboardInterrupt()
    signal.signal(signal.SIGINT, _sigint)

    total = 0
    if args.parallel > 1:
        if args.pool == "threads":
            from multiprocessing.dummy import Pool as ThreadPool
            with ThreadPool(processes=args.parallel) as pool:
                results = pool.starmap(run_and_mark, [(cfg, args.summary_csv, CHECKPOINT) for cfg in work])
        else:
            from multiprocessing import get_context
            ctx = get_context("spawn")  # safer on macOS/Python 3.13
            with ctx.Pool(processes=args.parallel) as pool:
                results = pool.starmap(run_and_mark, [(cfg, args.summary_csv, CHECKPOINT) for cfg in work])
        total = sum(results)
        print(f"\n✅ Parallel scrape done. Shards: {len(results)}, Records: {total}")
    else:
        for cfg in work:
            if should_stop():
                print("🛑 Stop requested; ending scheduler loop.")
                break
            total += run_and_mark(cfg, args.summary_csv, CHECKPOINT)
        print(f"\n✅ Serial scrape done. Shards: {len(work)}, Records: {total}")

    merge_shard_csvs(args.out_dir, args.merged_csv)
    export_excel_per_prefix(args.merged_csv, args.excel_out)
    print("🎉 All done.")

if __name__ == "__main__":
    main()
