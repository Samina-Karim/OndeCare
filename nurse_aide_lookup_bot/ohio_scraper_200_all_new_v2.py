#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Ohio Nurse Aide Registry scraper
- Prints running total after every page
- Supports sequential series of shards via:
  * --prefixes Aa Ab ...
  * --prefix-file shards.txt   (one prefix per line)
  * --letters-range A-C --shard-depth 2  (expands letter range with depth)
- Shard total read from pager; gap-fill pass scans pages 1..N and repeats until no progress
- Resume-safe per shard: skips already-written RegistryNumbers
- Resume page computed from ACTUAL rows-per-page (after setting 200/page unless --fast)
- If a page has zero new rows, skip ahead a few pages to find new material
- CSV output schema (strict UNKNOWN policy):
  FirstLetter,RegistryNumber,Name,LastKnownEmployer,EmployerCounty,OriginalApprovalDate,Expires,EligibleToWork,RegistryStatus
  * Only LastKnownEmployer and EmployerCounty may be "UNKNOWN"
- Parallel execution: --parallel N (with --pool threads|processes)
- Robust driver start with retries and automatic requeue-on-failure (once) in parallel mode
"""

import os, sys, csv, math, time, random, argparse, string, re, uuid, platform
from dataclasses import dataclass
from typing import List, Tuple, Optional, Dict, Set

RUN_ID = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]

# ---------- Selenium ----------
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait, Select
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, StaleElementReferenceException, WebDriverException, JavascriptException

# ---------- Config ----------
BASE_URL = "https://nurseaideregistry.odh.ohio.gov/Public/PublicNurseAideSearch"
WAIT_TIME = 30
ROWS_PER_PAGE = 200
STOP_FILE = ".STOP_OHIO"

OUT_DIR = "out"
CHECKPOINT = "ohio_finished_shards.txt"
ERROR_LOG = "errors.log"

FAST_MODE_DEFAULT = False
VIRTUAL_SCROLL_MAX_SWEEPS_FAST = 20
VIRTUAL_SCROLL_PLATEAU_DELTA = 3

# Driver start robustness
STARTUP_RETRIES = 5
STARTUP_BACKOFF = 1.6  # exponential backoff base

CSV_COLUMNS = [
    "FirstLetter","RegistryNumber","Name","LastKnownEmployer",
    "EmployerCounty","OriginalApprovalDate","Expires",
    "EligibleToWork","RegistryStatus"
]

# Only these columns may be UNKNOWN (by index in CSV_COLUMNS)
UNKNOWN_ALLOWED_IDXS = {3, 4}  # LastKnownEmployer, EmployerCounty

# ---------- Utils ----------
def human_delay(): time.sleep(random.uniform(0.9, 2.0))
def ensure_dir(p): os.makedirs(p, exist_ok=True)
def should_stop(): return os.path.exists(STOP_FILE)
def load_lines(p): return [x.strip() for x in open(p, encoding="utf-8")] if os.path.exists(p) else []
def save_line(p, t): open(p, "a", encoding="utf-8").write(t + "\n")

def log_error(prefix, reg, where, err, page=None):
    try:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{RUN_ID}\t{prefix}\t{reg}\t{where}\t{page or ''}\t{type(err).__name__}\t{str(err).strip()}\n"
        open(ERROR_LOG, "a", encoding="utf-8").write(line)
    except Exception:
        pass

# Hint setter for resume (data-page & visual value)
def _set_pager_data_page(driver, page_no: int) -> bool:
    """
    Set a hint on the pager (data-page) and reflect the value in the pager input.
    We still navigate using goto_page(); this is mainly a hint/debug aid.
    """
    try:
        driver.execute_script("""
            try {
              var p = String(arguments[0]);
              var inp = document.querySelector('.k-pager-input input');
              if (inp) {
                inp.setAttribute('data-page', p);
                inp.value = p;
              }
              var pager = document.querySelector('.k-pager-wrap,.k-pager');
              if (pager) pager.setAttribute('data-page', p);
            } catch(e) {}
        """, int(max(1, page_no)))
        return True
    except Exception:
        return False

# ---------- Driver ----------
def make_driver(ua: Optional[str]=None, proxy: Optional[str]=None) -> webdriver.Chrome:
    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--window-size=1400,980")
    if ua: opts.add_argument(f"--user-agent={ua}")
    if proxy: opts.add_argument(f"--proxy-server={proxy}")

    last_err = None
    # Stagger starts a bit to avoid simultaneous chromedriver spawns
    time.sleep(random.uniform(0.2, 1.4))

    for attempt in range(1, STARTUP_RETRIES + 1):
        try:
            drv = webdriver.Chrome(options=opts)
            return drv
        except WebDriverException as e:
            last_err = e
            # backoff + jitter
            delay = (STARTUP_BACKOFF ** attempt) + random.uniform(0.0, 0.8)
            try:
                open(ERROR_LOG, "a", encoding="utf-8").write(
                    f"{time.strftime('%Y-%m-%d %H:%M:%S')}\tDRIVER_START\tattempt={attempt}\t{repr(e)}\n"
                )
            except Exception:
                pass
            time.sleep(delay)

    raise WebDriverException(f"Failed to start ChromeDriver after {STARTUP_RETRIES} attempts: {last_err!r}")

def hard_stop_driver(d):
    try: d.quit()
    except: pass

# ---------- Kendo helpers ----------
def pager_info_text(d) -> str:
    try: return d.find_element(By.CSS_SELECTOR, "span.k-pager-info.k-label").text
    except: return ""

def read_total_from_pager(d, timeout=10) -> Optional[int]:
    end = time.time() + timeout
    pattern = re.compile(r"\bof\s+([\d,]+)\s+items?\b", re.I)
    selectors = [".k-pager-info.k-label", ".k-pager-info", ".k-pager-wrap .k-pager-info", "span.k-label"]
    while time.time() < end:
        try:
            elems = d.find_elements(By.CSS_SELECTOR, ", ".join(selectors))
        except Exception:
            elems = []
        for el in elems:
            try:
                txt = (el.text or "").strip()
                if not txt:
                    txt = d.execute_script("return arguments[0].innerText || arguments[0].textContent || '';", el) or ""
                txt = " ".join(txt.replace("\u00A0"," ").split())
                m = pattern.search(txt)
                if m:
                    return int(m.group(1).replace(",", ""))
            except Exception:
                continue
        time.sleep(0.1)
    return None

def wait_overlays_clear(d, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        try:
            overlays = d.find_elements(By.CSS_SELECTOR, ".k-overlay, .k-loading-mask, .modal-backdrop")
            if not any(o.is_displayed() for o in overlays):
                return True
        except Exception:
            return True
        time.sleep(0.1)
    return False

def force_page_size_via_js(d, n=ROWS_PER_PAGE) -> bool:
    js = """
    try {
        var s=document.querySelector('.k-pager-sizes select');
        if(!s) return false;
        for (var i=0;i<s.options.length;i++){
            var o=s.options[i];
            if (o.value==String(arguments[0]) || o.text==String(arguments[0])){ s.selectedIndex=i; s.dispatchEvent(new Event('change',{bubbles:true})); return true;}
        }
        return false;
    } catch(e){return false;}
    """
    try: ok = bool(d.execute_script(js, n))
    except JavascriptException: ok = False
    if ok:
        try: WebDriverWait(d, WAIT_TIME).until(EC.presence_of_all_elements_located((By.CSS_SELECTOR, "tr.k-master-row")))
        except: pass
    return ok

def set_rows_per_page_safely(d, w, n=ROWS_PER_PAGE) -> bool:
    try:
        sel = w.until(EC.presence_of_element_located((By.CSS_SELECTOR, ".k-pager-sizes select")))
        before = len(d.find_elements(By.CSS_SELECTOR, "tr.k-master-row"))
        Select(sel).select_by_value(str(n))
        w.until(lambda x: len(x.find_elements(By.CSS_SELECTOR, "tr.k-master-row")) != before or "No items" in pager_info_text(x))
        return True
    except Exception:
        return force_page_size_via_js(d, n)

def get_current_page(d) -> Optional[int]:
    try:
        s = d.find_element(By.CSS_SELECTOR, ".k-pager-numbers .k-selected, .k-pager-numbers .k-state-selected")
        return int(s.text.strip())
    except Exception:
        try:
            i = d.find_element(By.CSS_SELECTOR, ".k-pager-input input")
            return int(i.get_attribute("value") or "1")
        except Exception:
            return None

def click_next_page(d, w) -> bool:
    try:
        btn = d.find_element(By.CSS_SELECTOR, "a[aria-label='Go to the next page']")
        cls = (btn.get_attribute("class") or "").lower()
        if "k-state-disabled" in cls or "k-disabled" in cls:
            return False
        btn.click()
        WebDriverWait(d, WAIT_TIME).until(lambda x: x.find_elements(By.CSS_SELECTOR, "tr.k-master-row"))
        return True
    except Exception:
        return False

def goto_page(d, w, n) -> bool:
    try:
        i = w.until(EC.presence_of_element_located((By.CSS_SELECTOR, ".k-pager-input input")))
        i.clear(); i.send_keys(str(n)); i.send_keys(Keys.ENTER)
        w.until(EC.presence_of_all_elements_located((By.CSS_SELECTOR, "tr.k-master-row")))
        return True
    except Exception:
        return False

# ---------- Search ----------
def open_search_page(d, w):
    d.get(BASE_URL)
    w.until(EC.presence_of_element_located((By.ID, "FirstName")))

def handle_global_alert(d, timeout=3):
    end = time.time() + timeout
    while time.time() < end:
        try:
            alert = d.find_element(By.ID, "globalAlertWindow")
            if alert.is_displayed():
                try: d.find_element(By.ID, "btnOk").click()
                except Exception:
                    try: d.execute_script("try{ GlobalAlertDialogClose('Ok',''); }catch(e){}")
                    except Exception: pass
                wait_overlays_clear(d, 2)
                return True
        except Exception:
            pass
        time.sleep(0.1)
    return False

def submit_search(d, w, prefix: str):
    f = w.until(EC.presence_of_element_located((By.ID, "FirstName")))
    f.clear(); f.send_keys(prefix)
    w.until(EC.element_to_be_clickable((By.ID, "btPublicNurseAideSearch"))).click()
    try: w.until(EC.element_to_be_clickable((By.ID, "btnContinue"))).click()
    except TimeoutException: pass
    _ = handle_global_alert(d, timeout=1)
    w.until(lambda x: x.find_elements(By.CSS_SELECTOR, "tr.k-master-row") or "No items" in pager_info_text(x))
    return "ok"

# ---------- Robust details parser (handles <strong>Label:</strong> Value) ----------
def _norm_key(txt: str) -> str:
    return " ".join((txt or "").replace("\u00A0", " ").strip().strip(":").split())

def _get_inner_text(driver, el):
    try:
        return (driver.execute_script(
            "return (arguments[0].innerText || arguments[0].textContent || '').toString();", el
        ) or "").strip()
    except Exception:
        try:
            return (el.text or "").strip()
        except Exception:
            return ""

def parse_details_page(driver) -> Dict[str, str]:
    """
    Robust details parser that handles:
      - table rows
      - dt/dd pairs
      - label + sibling
      - <strong> + trailing text/element
      - final regex pass over the entire panel text
    Returns a flat dict of {label: value}.
    """
    data: Dict[str, str] = {}

    # 0) Find the details container (be generous)
    container = None
    for sel in [
        "#publicNurseAide", "fieldset#publicNurseAide",
        "#nurseAideDetails", ".nurse-aide-details", ".details", "section"
    ]:
        try:
            el = driver.find_element(By.CSS_SELECTOR, sel)
            if el.is_displayed():
                container = el
                break
        except Exception:
            continue
    if container is None:
        try:
            container = driver.find_element(By.TAG_NAME, "body")
        except Exception:
            container = None

    # 1) Tables
    try:
        rows = driver.find_elements(By.CSS_SELECTOR, "table tr")
        for tr in rows:
            try:
                tds = tr.find_elements(By.TAG_NAME, "td")
                if len(tds) == 2:
                    k = _norm_key(tds[0].text)
                    v = (tds[1].text or "").strip()
                    if k:
                        data[k] = v
            except Exception:
                continue
    except Exception:
        pass

    # 2) dt/dd
    try:
        dts = driver.find_elements(By.CSS_SELECTOR, "dt")
        for dt in dts:
            try:
                k = _norm_key(dt.text)
                dd = dt.find_element(By.XPATH, "following-sibling::dd[1]")
                v = (dd.text or "").strip()
                if k:
                    data[k] = v
            except Exception:
                continue
    except Exception:
        pass

    # 3) label + sibling
    try:
        labels = driver.find_elements(By.CSS_SELECTOR, "label")
        for lb in labels:
            try:
                k = _norm_key(lb.text)
                if not k:
                    continue
                v = ""
                try:
                    sib = lb.find_element(By.XPATH, "following-sibling::*[1]")
                    v = (sib.text or "").strip()
                except Exception:
                    pass
                if not v:
                    for attr in ("value", "innerText", "textContent"):
                        try:
                            tmp = lb.get_attribute(attr)
                            if tmp:
                                v = tmp.strip(); break
                        except Exception:
                            pass
                if v:
                    data.setdefault(k, v)
            except Exception:
                continue
    except Exception:
        pass

    # 4) <strong>/<b> Key: Value
    try:
        if container:
            strongs = container.find_elements(By.CSS_SELECTOR, "strong, b")
            for st in strongs:
                try:
                    k = _norm_key(st.text)
                    if not k:
                        continue
                    v = ""
                    try:
                        v = driver.execute_script("""
                            var n = arguments[0];
                            var t = '';
                            var s = n.nextSibling;
                            var limit = 5;
                            while (s && limit-- > 0) {
                              if (s.nodeType === Node.TEXT_NODE) {
                                t += s.textContent;
                                s = s.nextSibling;
                                break;
                              } else if (s.nodeType === Node.ELEMENT_NODE) {
                                var inner = (s.innerText || s.textContent || '').trim();
                                if (inner) { t = inner; }
                                break;
                              } else {
                                s = s.nextSibling;
                              }
                            }
                            return (t || '').trim();
                        """, st) or ""
                    except Exception:
                        v = ""
                    if not v:
                        try:
                            sib = st.find_element(By.XPATH, "following-sibling::*[1]")
                            v = _get_inner_text(driver, sib)
                        except Exception:
                            pass
                    if not v:
                        try:
                            parent = st.find_element(By.XPATH, "..")
                            block_text = _get_inner_text(driver, parent)
                            m = re.search(rf"{re.escape(k)}\s*:\s*(.+)", block_text, re.I)
                            if m:
                                v = m.group(1).strip()
                                v = re.split(r"\b[A-Z][A-Za-z ]+:\s*", v)[0].strip()
                        except Exception:
                            pass
                    if v:
                        data[k] = v
                except Exception:
                    continue
    except Exception:
        pass

    # 5) Fallback: parse whole container text
    try:
        if container:
            panel_text = _get_inner_text(driver, container)
        else:
            panel_text = _get_inner_text(driver, driver.find_element(By.TAG_NAME, "body"))
        if panel_text:
            lines = [ln.strip() for ln in panel_text.splitlines() if ln.strip()]
            for ln in lines:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    k = _norm_key(k)
                    if k and v.strip():
                        data.setdefault(k, v.strip())
    except Exception:
        pass

    return data

def pick(d: Dict[str,str], *cand) -> str:
    for c in cand:
        for k,v in d.items():
            if k.strip().lower() == c.lower():
                return v.strip()
    lc = {k.lower(): v for k,v in d.items()}
    for c in cand:
        for k,v in lc.items():
            if c.lower() in k:
                return v.strip()
    return "UNKNOWN"

def details_to_row(prefix: str, reg: str, name: str, details: Dict[str,str]) -> List[str]:
    last_emp = pick(details, "Last Known Employer", "Employer", "Last Employer")
    county   = pick(details, "Employer County", "County")
    orig_dt  = pick(details, "Original Approval Date", "Original Approval", "Start Date", "Certificate Issued", "Issue Date")
    expires  = pick(details, "Expires", "Expiration Date", "Certificate Expiration Date")
    eligible = pick(details, "Eligible To Work", "Eligible to Work", "Eligibility", "Work Eligibility")
    status   = pick(details, "Registry Status", "Status", "State", "Standing")
    # Name comes from grid; keep as-is
    return [prefix, reg, name or "UNKNOWN", last_emp, county, orig_dt, expires, eligible, status]

# ---------- UNKNOWN policy helpers ----------
def row_has_forbidden_unknown(row: List[str]) -> bool:
    """
    Only LastKnownEmployer (idx 3) and EmployerCounty (idx 4) may be UNKNOWN.
    Anything else UNKNOWN => forbidden.
    """
    for i, v in enumerate(row):
        if v == "UNKNOWN" and i not in UNKNOWN_ALLOWED_IDXS:
            return True
    return False

def try_fetch_complete_row(d, prefix: str, name: str, reg: str, attempts: int = 3, cool: float = 0.2) -> Optional[List[str]]:
    """
    Open Details -> parse -> map to CSV row.
    If forbidden UNKNOWNs appear, retry up to `attempts`.
    """
    for k in range(1, attempts + 1):
        details = {}
        try:
            details = open_and_extract_details_by_reg(d, reg, prefix)
        except Exception as e:
            log_error(prefix, reg, "try_fetch_complete_row", e, page=get_current_page(d))
            details = {}

        row = details_to_row(prefix, reg, name, details)

        if not row_has_forbidden_unknown(row):
            return row

        # tiny cool-down + a small "jiggle" (scroll container) to nudge lazy content
        try:
            container = d.find_element(By.CSS_SELECTOR, "#publicNurseAide, fieldset#publicNurseAide, #nurseAideDetails, .nurse-aide-details")
            d.execute_script("try{arguments[0].scrollTop = arguments[0].scrollHeight;}catch(e){}", container)
        except Exception:
            pass
        time.sleep(cool * k)

    return None  # still incomplete

# ---------- Row scraping & virtual-scroll ----------
def scrape_current_page_basic(d, prefix: str) -> List[Tuple[str, str, str]]:
    out = []
    for row in d.find_elements(By.CSS_SELECTOR, "tr.k-master-row"):
        try:
            reg = row.find_element(By.CSS_SELECTOR, "td[data-field='RegistryNumber']").text.strip()
            name = row.find_element(By.CSS_SELECTOR, "td[data-field='Name']").text.strip()
            if reg:
                out.append((prefix, name, reg))
        except Exception:
            continue
    return out

def gather_all_page_rows(d, prefix: str, max_sweeps: int = 200, plateau_allow: int = 4) -> List[Tuple[str, str, str]]:
    """
    Collect ALL rows on the current rendered page, handling Kendo virtualization.
    We keep scrolling the grid container and de-duplicating RegistryNumber until growth plateaus.
    """
    out = scrape_current_page_basic(d, prefix)
    try:
        cont = d.find_element(By.CSS_SELECTOR, ".k-grid-content, .k-virtual-content, div[data-role='grid'] .k-grid-content")
    except Exception:
        cont = None
    if not cont:
        return out

    seen_regs = {r[2] for r in out}
    plateau = 0
    for _ in range(max_sweeps):
        before = len(seen_regs)
        try:
            d.execute_script("arguments[0].scrollTop = arguments[0].scrollTop + arguments[0].clientHeight;", cont)
        except Exception:
            pass
        time.sleep(0.05)
        more = scrape_current_page_basic(d, prefix)
        for rec in more:
            if rec[2] not in seen_regs:
                out.append(rec)
                seen_regs.add(rec[2])
        delta = len(seen_regs) - before
        plateau = plateau + 1 if delta < 3 else 0  # <3 new entries = low growth
        if plateau >= plateau_allow:
            break

    # Reset to top so pager input/next behaves
    try:
        d.execute_script("arguments[0].scrollTop = 0;", cont)
    except Exception:
        pass
    return out

def click_next_or_goto(d, w) -> bool:
    """Try 'next' else goto(current+1)."""
    if click_next_page(d, w):
        return True
    cur = get_current_page(d) or 1
    return goto_page(d, w, cur + 1)

def current_rows_per_page(d) -> int:
    """Best-effort rows-per-page."""
    try:
        sel = d.find_element(By.CSS_SELECTOR, ".k-pager-sizes select")
        val = sel.get_attribute("value") or sel.get_attribute("data-value") or ""
        n = int(val) if val and val.isdigit() else None
        if n and n > 0:
            return n
    except Exception:
        pass
    rows = gather_all_page_rows(d, "__probe__", max_sweeps=80)
    return max(1, len(rows))

def compute_total_pages(d, total_expected: int) -> int:
    rpp = current_rows_per_page(d)
    return math.ceil(total_expected / rpp) if total_expected else 0

# ---------- Details open/parse wrappers ----------
def click_details_for_reg(d, reg: str) -> bool:
    js = r"""
    var rn = arguments[0];
    try {
      var xp = "//tr[contains(@class,'k-master-row')][td[@data-field='RegistryNumber' and normalize-space(text())='"+rn+"']]//a[contains(@class,'k-grid-Details')]";
      var n = document.evaluate(xp, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue;
      if(n){n.click();return true;}
    }catch(e){}
    return false;
    """
    try: return bool(d.execute_script(js, reg))
    except Exception: return False

def show_list_results(d, wait_timeout=WAIT_TIME) -> bool:
    try: d.execute_script("try{ if(window.Public && Public.nurseAideShowListResults) Public.nurseAideShowListResults(); }catch(e){}")
    except Exception: pass
    try: d.execute_script("var b=document.getElementById('btNurseAideShowListResults'); if(b){ b.click(); }")
    except Exception: pass
    end = time.time() + wait_timeout
    while time.time() < end:
        _ = handle_global_alert(d, timeout=0)
        if d.find_elements(By.CSS_SELECTOR, "tr.k-master-row"): return True
        time.sleep(0.2)
    return False

def open_and_extract_details_by_reg(d, reg: str, prefix: str) -> Dict[str,str]:
    expected_page = get_current_page(d)
    if not click_details_for_reg(d, reg):
        return {}
    try:
        WebDriverWait(d, WAIT_TIME).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "#btNurseAideShowListResults, #publicNurseAide, fieldset#publicNurseAide"))
        )
        # nudge lazy content by touching the container a bit
        try:
            container = d.find_element(By.CSS_SELECTOR, "#publicNurseAide, fieldset#publicNurseAide, #nurseAideDetails, .nurse-aide-details")
            d.execute_script("try{arguments[0].scrollTop = 0;}catch(e){}", container)
            d.execute_script("try{arguments[0].scrollTop = arguments[0].scrollHeight;}catch(e){}", container)
        except Exception:
            pass
        time.sleep(0.05)
    except TimeoutException as e:
        log_error(prefix, reg, "open_details_wait", e, page=expected_page)
        return {}
    details = {}
    try:
        details = parse_details_page(d)
    except StaleElementReferenceException as e:
        log_error(prefix, reg, "parse_details_stale", e, page=expected_page)
        details = {}
    if not show_list_results(d):
        try: d.execute_script("try{ if(window.Public && Public.nurseAideShowListResults) Public.nurseAideShowListResults(); }catch(e){}")
        except Exception: pass
        time.sleep(0.4)
    return details

# ---------- Worker ----------
@dataclass
class WorkerConfig:
    prefix: str
    out_dir: str
    ua: Optional[str]
    proxy: Optional[str]
    fast: bool

def run_shard(cfg: WorkerConfig) -> Dict[str,int]:
    if should_stop():
        print(f"🛑 [{cfg.prefix}] stop requested before start; skipping.")
        return {"Prefix": cfg.prefix, "TotalCollected": 0, "TotalExpected": 0}

    ensure_dir(cfg.out_dir)
    shard_csv = os.path.join(cfg.out_dir, f"ohio_{cfg.prefix}.csv")

    # Resume: load existing seen regs
    seen: Set[str] = set()
    exists = os.path.exists(shard_csv)
    if exists:
        try:
            with open(shard_csv, newline="", encoding="utf-8") as rf:
                rr = csv.DictReader(rf)
                for row in rr:
                    r = (row.get("RegistryNumber") or "").strip()
                    if r: seen.add(r)
            print(f"↺ [{cfg.prefix}] resuming with {len(seen)} already in CSV")
        except Exception as e:
            print(f"⚠️ [{cfg.prefix}] resume load failed: {e}")

    f_out = open(shard_csv, "a" if exists else "w", newline="", encoding="utf-8")
    writer = csv.writer(f_out)
    if not exists:
        writer.writerow(CSV_COLUMNS)

    # Robust driver creation with retries (independent of make_driver retries)
    d = None
    last_err = None
    for attempt in range(1, STARTUP_RETRIES + 1):
        try:
            d = make_driver(cfg.ua, cfg.proxy)
            break
        except Exception as e:
            last_err = e
            print(f"⚠️ [{cfg.prefix}] driver start retry {attempt}/{STARTUP_RETRIES}: {e!r}")
            time.sleep((STARTUP_BACKOFF ** attempt) + random.uniform(0, 0.6))
    if d is None:
        print(f"❌ [{cfg.prefix}] giving up starting driver: {last_err!r}")
        return {"Prefix": cfg.prefix, "TotalCollected": 0, "TotalExpected": 0}

    w = WebDriverWait(d, WAIT_TIME)

    try:
        print(f"\n🔎 [{cfg.prefix}] starting (UA={'default' if not cfg.ua else 'set'}, PROXY={'none' if not cfg.proxy else 'set'})")
        open_search_page(d, w)
        submit_search(d, w, cfg.prefix)

        # Set rows-per-page first (unless fast), THEN compute resume page
        if not cfg.fast:
            if set_rows_per_page_safely(d, w, ROWS_PER_PAGE):
                print(f"✅ [{cfg.prefix}] set {ROWS_PER_PAGE}/page")

        # Compute resume page using ACTUAL rows-per-page
        if exists and len(seen) > 0:
            try:
                rpp = current_rows_per_page(d)  # typically 200, or ~10 in --fast
            except Exception:
                rpp = ROWS_PER_PAGE if not cfg.fast else 10
            resume_page = max(1, (len(seen) // max(1, rpp)) + 1)
            _set_pager_data_page(d, resume_page)  # debug hint only
            if goto_page(d, w, resume_page):
                print(f"↪️  [{cfg.prefix}] resumed at page {resume_page} (rpp={rpp}, seen={len(seen)})")
            else:
                print(f"⚠️ [{cfg.prefix}] could not jump to resume page {resume_page}; continuing from current")

        total_expected = read_total_from_pager(d, timeout=10) or 0
        print(f"📊 [{cfg.prefix}] total expected = {total_expected}")
        try:
            rpp_dbg = current_rows_per_page(d)
            print(f"📄 [{cfg.prefix}] rows-per-page detected = {rpp_dbg}")
        except Exception:
            pass

        pages = 0
        added_this_run = 0

        # -------- Main pagination loop --------
        while True:
            rows = gather_all_page_rows(d, cfg.prefix)

            # If this page would add nothing new, try to skip ahead a few pages.
            if rows and all((rec[2] in seen) for rec in rows):
                skip_attempts = 5
                while skip_attempts > 0:
                    if not click_next_or_goto(d, w):
                        break
                    human_delay()
                    rows = gather_all_page_rows(d, cfg.prefix)
                    if rows and any((rec[2] not in seen) for rec in rows):
                        break
                    skip_attempts -= 1

            # First pass: attempt fetches; keep a retry queue for incomplete rows
            retry_queue: List[Tuple[str, str]] = []  # (name, reg)

            for (_p, name, reg) in rows:
                if reg in seen: continue
                row = try_fetch_complete_row(d, cfg.prefix, name, reg, attempts=3, cool=0.2)
                if row is None:
                    # queue for after-page retries
                    retry_queue.append((name, reg))
                    continue
                writer.writerow(row)
                f_out.flush()
                seen.add(reg)
                added_this_run += 1

            # Second pass: retry any incomplete rows a few more times
            if retry_queue:
                still_bad = []
                for name, reg in retry_queue:
                    if reg in seen:
                        continue
                    row = try_fetch_complete_row(d, cfg.prefix, name, reg, attempts=2, cool=0.35)
                    if row is None:
                        # log and keep for gap-fill passes; do not write now
                        log_error(cfg.prefix, reg, "retry_incomplete_row", Exception("forbidden UNKNOWNs"), page=get_current_page(d))
                        still_bad.append((name, reg))
                    else:
                        writer.writerow(row)
                        f_out.flush()
                        seen.add(reg)
                        added_this_run += 1

            pages += 1
            print(f"📈 [{cfg.prefix}] page {pages} -> collected {len(seen)} / {total_expected or 'Unknown'}")

            if total_expected and len(seen) >= total_expected:
                break
            if not click_next_or_goto(d, w):
                break
            human_delay()

        # -------- Gap fill: sweep pages 1..N; repeat passes until no progress --------
        if total_expected and len(seen) < total_expected:
            passes = 0
            while len(seen) < total_expected and passes < 4:  # up to 4 passes
                passes += 1
                gained_this_pass = 0

                total_pages = compute_total_pages(d, total_expected)
                if total_pages <= 0:
                    total_pages = 9999  # safety

                print(f"🔁 [{cfg.prefix}] gap-fill pass {passes}: pages≈{total_pages}, collected={len(seen)}/{total_expected}")

                goto_page(d, w, 1)
                page = 1
                while True:
                    rows = gather_all_page_rows(d, cfg.prefix)

                    # Skip-forward in gap-fill if page has no new rows
                    if rows and all((rec[2] in seen) for rec in rows):
                        skip_attempts = 5
                        while skip_attempts > 0:
                            if not click_next_or_goto(d, w):
                                break
                            human_delay()
                            rows = gather_all_page_rows(d, cfg.prefix)
                            if rows and any((rec[2] not in seen) for rec in rows):
                                break
                            skip_attempts -= 1

                    retry_queue: List[Tuple[str, str]] = []

                    for (_p, name, reg) in rows:
                        if reg in seen: continue
                        row = try_fetch_complete_row(d, cfg.prefix, name, reg, attempts=3, cool=0.25)
                        if row is None:
                            retry_queue.append((name, reg))
                            continue
                        writer.writerow(row)
                        f_out.flush()
                        seen.add(reg)
                        gained_this_pass += 1
                        if total_expected and len(seen) >= total_expected:
                            break

                    # after-page retry for gap-fill
                    if retry_queue and (not total_expected or len(seen) < total_expected):
                        for name, reg in list(retry_queue):
                            if reg in seen:
                                continue
                            row = try_fetch_complete_row(d, cfg.prefix, name, reg, attempts=2, cool=0.35)
                            if row is not None:
                                writer.writerow(row)
                                f_out.flush()
                                seen.add(reg)
                                gained_this_pass += 1

                    print(f"📈 [{cfg.prefix}] gap-scan page {get_current_page(d) or page} -> collected {len(seen)} / {total_expected}")

                    if total_expected and len(seen) >= total_expected:
                        break

                    page += 1
                    if total_pages and page > total_pages:
                        break
                    if not click_next_or_goto(d, w):
                        break
                    human_delay()

                if gained_this_pass == 0:
                    print(f"ℹ️ [{cfg.prefix}] no gain in pass {passes}; stopping gap-fill.")
                    break

        print(f"✅ [{cfg.prefix}] done: collected {len(seen)} (added {added_this_run} this run)")
        return {"Prefix": cfg.prefix, "TotalCollected": len(seen), "TotalExpected": total_expected}
    finally:
        try: f_out.close()
        except: pass
        hard_stop_driver(d)

# ---------- Shard series helpers ----------
def expand_letters_range(letters_range: str) -> List[str]:
    m = re.fullmatch(r"\s*([A-Za-z])\s*-\s*([A-Za-z])\s*", letters_range or "")
    if not m:
        raise ValueError("letters-range must look like A-C")
    a, b = m.group(1).upper(), m.group(2).upper()
    if ord(a) > ord(b): a, b = b, a
    return [chr(c) for c in range(ord(a), ord(b)+1)]

def build_prefixes(args) -> List[str]:
    if args.prefixes:
        return [p.strip() for p in args.prefixes if p.strip()]
    if args.prefix_file:
        vals = [p.strip() for p in load_lines(args.prefix_file) if p.strip()]
        return vals
    if args.letters_range:
        letters = expand_letters_range(args.letters_range)
        depth = max(1, args.shard_depth)
        if depth == 1:
            return letters
        tails = [""]
        for _ in range(depth - 1):
            tails = [p + c for p in tails for c in string.ascii_lowercase]
        out = []
        for L in letters:
            out.extend([L + t for t in tails])
        return out
    if args.letter:
        depth = args.shard_depth
        base = args.letter.upper()[0]
        if depth == 1:
            return [base]
        tails = [""]
        for _ in range(depth - 1):
            tails = [p + c for p in tails for c in string.ascii_lowercase]
        return [base + t for t in tails]
    return [chr(65 + i) for i in range(26)]

# ---------- Main ----------
def main():
    ap = argparse.ArgumentParser(description="Ohio Nurse Aide scraper with running totals, shard series support, resume page based on actual RPP, strict UNKNOWN policy, skip-forward, and parallel execution.")
    # Series selection
    ap.add_argument("--prefixes", nargs="*", help="Explicit list of prefixes (e.g., Aa Ab Ac)")
    ap.add_argument("--prefix-file", help="Path to a file with one prefix per line")
    ap.add_argument("--letters-range", help="Inclusive letters range (e.g., A-C). Combine with --shard-depth.")
    ap.add_argument("--letter", help="Single starting letter A–Z. Combine with --shard-depth.")
    ap.add_argument("--shard-depth", type=int, default=1, help="Depth: 1='A', 2='Aa..Az', 3='Aaa..Azz'")
    # Behavior
    ap.add_argument("--fast", action="store_true", default=FAST_MODE_DEFAULT, help="Skip forcing 200/page; use quick virtual scroll")
    ap.add_argument("--resume", action="store_true", help=f"Skip shards present in checkpoint ({CHECKPOINT})")
    ap.add_argument("--out-dir", default=OUT_DIR)
    # Parallelism
    ap.add_argument("--parallel", type=int, default=1, help="Number of shards to run concurrently")
    ap.add_argument("--pool", choices=["threads","processes"],
                    default=("threads" if platform.system() == "Darwin" else "processes"),
                    help="Execution pool type (threads recommended on macOS)")
    args = ap.parse_args()

    ensure_dir(args.out_dir)

    # Build series
    prefixes = build_prefixes(args)

    # Optional resume (worklist level)
    if args.resume:
        done = set(load_lines(CHECKPOINT))
        prefixes = [p for p in prefixes if p not in done]

    if not prefixes:
        print("Nothing to do."); return

    # Build work configs
    work = [WorkerConfig(prefix=p, out_dir=args.out_dir, ua=None, proxy=None, fast=args.fast) for p in prefixes]

    total_all = 0

    if args.parallel > 1 and len(work) > 1:
        from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor, as_completed
        Executor = ThreadPoolExecutor if args.pool == "threads" else ProcessPoolExecutor
        print(f"⚙️  Running up to {args.parallel} shards in parallel using {args.pool} pool...")
        with Executor(max_workers=args.parallel) as ex:
            futures = {ex.submit(run_shard, cfg): cfg for cfg in work}
            requeued = set()
            for fut in as_completed(futures):
                cfg = futures[fut]
                try:
                    st = fut.result()
                except Exception as e:
                    print(f"❌ [{cfg.prefix}] failed with exception: {e!r}")
                    if cfg.prefix not in requeued:
                        print(f"↻ [{cfg.prefix}] requeuing once after failure…")
                        nf = ex.submit(run_shard, cfg)
                        futures[nf] = cfg
                        requeued.add(cfg.prefix)
                    continue
                save_line(CHECKPOINT, cfg.prefix)  # parent-only write
                total_all += st.get("TotalCollected", 0)
    else:
        for cfg in work:
            if should_stop():
                print("🛑 Stop requested; breaking series.")
                break
            st = run_shard(cfg)
            save_line(CHECKPOINT, cfg.prefix)
            total_all += st.get("TotalCollected", 0)

    print(f"\n🎉 Series complete. Shards run: {len(prefixes)}, Total records collected: {total_all}")

if __name__ == "__main__":
    main()
