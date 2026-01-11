#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse
import re
import time
from typing import Optional, Tuple

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    TimeoutException,
    ElementClickInterceptedException,
    StaleElementReferenceException,
)

URL = "https://nurseaideregistry.odh.ohio.gov/Public/PublicNurseAideSearch"

# Simple timing knobs (kept small for single-shot use)
SEARCH_WAIT = 15      # overall wait to find page/search controls
OVERLAY_TIMEOUT = 8   # time to wait for Kendo overlays to clear
PAGER_TIMEOUT = 10    # time to parse the pager label

def build_driver(headful: bool = False) -> webdriver.Chrome:
    opts = Options()
    if not headful:
        opts.add_argument("--headless=new")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--window-size=1280,900")
    opts.add_argument("--incognito")
    opts.add_argument("--blink-settings=imagesEnabled=false")
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)
    try:
        opts.page_load_strategy = "eager"
    except Exception:
        pass

    try:
        from webdriver_manager.chrome import ChromeDriverManager
        driver = webdriver.Chrome(ChromeDriverManager().install(), options=opts)
    except Exception:
        driver = webdriver.Chrome(options=opts)

    driver.set_page_load_timeout(30)
    return driver

def wait_overlays_clear(driver, timeout=OVERLAY_TIMEOUT) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            overlays = driver.find_elements(
                By.CSS_SELECTOR, ".k-overlay, .k-loading-mask, .modal-backdrop"
            )
            if not any(o.is_displayed() for o in overlays):
                return True
        except Exception:
            return True
        time.sleep(0.15)
    return False

def robust_click(driver, elem, wait_after=0.15):
    try:
        elem.click(); time.sleep(wait_after); return
    except (ElementClickInterceptedException, StaleElementReferenceException):
        pass
    wait_overlays_clear(driver)
    try:
        driver.execute_script(
            "try{arguments[0].scrollIntoView({block:'center'});}catch(e){}", elem
        )
    except Exception:
        pass
    try:
        ActionChains(driver).move_to_element(elem).pause(0.02).click().perform()
        time.sleep(wait_after); return
    except Exception:
        pass
    try:
        driver.execute_script("try{arguments[0].click();}catch(e){}", elem)
        time.sleep(wait_after); return
    except Exception:
        pass

def wait_for_any(driver, locators, timeout=SEARCH_WAIT):
    end_time = time.time() + timeout
    last_exc = None
    while time.time() < end_time:
        for by, sel in locators:
            try:
                el = WebDriverWait(driver, 1.5).until(
                    EC.visibility_of_element_located((by, sel))
                )
                return el
            except Exception as e:
                last_exc = e
        time.sleep(0.1)
    raise TimeoutException(f"Could not find expected element. Last error: {last_exc}")

def open_search_page(driver):
    driver.get(URL)
    first_name_locators = [
        (By.CSS_SELECTOR, '#FirstName'),
        (By.CSS_SELECTOR, 'input[name="FirstName"]'),
        (By.XPATH, '//label[contains(.,"First Name")]/following::input[1]'),
        (By.XPATH, '//input[contains(@placeholder, "First Name") or contains(@aria-label,"First Name")]'),
        (By.CSS_SELECTOR, 'input[type="text"]'),
    ]
    return wait_for_any(driver, first_name_locators)

def clear_and_type(el, text):
    try:
        el.clear()
    except Exception:
        el.send_keys(Keys.CONTROL, "a")
        el.send_keys(Keys.DELETE)
    el.send_keys(text)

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

def click_search_and_handle_continue(driver):
    wait_overlays_clear(driver)
    search_locators = [
        (By.ID, "btPublicNurseAideSearch"),
        (By.XPATH, '//button[normalize-space()="Search"]'),
        (By.CSS_SELECTOR, 'button[type="submit"]'),
        (By.XPATH, '//input[@type="submit" and (contains(@value,"Search") or contains(@aria-label,"Search"))]'),
        (By.XPATH, '//button[contains(.,"Search")]'),
    ]
    btn = wait_for_any(driver, search_locators)
    robust_click(driver, btn)

    # "Continue" confirmation (if shown)
    try:
        cont = WebDriverWait(driver, 3).until(EC.element_to_be_clickable((By.ID, "btnContinue")))
        robust_click(driver, cont)
    except TimeoutException:
        pass

    # ENTER fallback
    try:
        first_name = driver.find_element(By.ID, "FirstName")
        first_name.send_keys(Keys.ENTER)
    except Exception:
        pass

    _ = handle_global_alert(driver, timeout=1)
    wait_overlays_clear(driver)

def normalize_text(txt: str) -> str:
    if not txt:
        return ""
    txt = txt.replace("\u00A0", " ").replace("\u2013", "-").replace("\u2014", "-")
    return " ".join(txt.split())

def read_total_from_pager(driver, timeout=PAGER_TIMEOUT) -> Optional[int]:
    end = time.time() + timeout
    pattern = re.compile(r"\bof\s+([\d,]+)\s+items?\b", re.I)
    selectors = [
        ".k-pager-info.k-label",
        ".k-pager-info",
        ".k-pager-wrap .k-pager-info",
        "span.k-label",
    ]
    while time.time() < end:
        try:
            elems = driver.find_elements(By.CSS_SELECTOR, ", ".join(selectors))
        except Exception:
            elems = []
        for el in elems:
            try:
                txt = (el.text or "").strip()
                if not txt:
                    txt = driver.execute_script(
                        "return arguments[0].innerText || arguments[0].textContent || '';", el
                    ) or ""
                    txt = txt.strip()
                txt = normalize_text(txt)
                m = pattern.search(txt)
                if m:
                    return int(m.group(1).replace(",", ""))
            except Exception:
                continue
        time.sleep(0.1)
    return None

def query_single_shard(shard: str, headful: bool = False) -> Tuple[int, str]:
    """
    Returns (count, status) where status in {'ok','no_records','pager_fallback_rowcount','error'}.
    """
    driver = build_driver(headful=headful)
    try:
        # Open and detect
        first_name = open_search_page(driver)

        # If captcha is present (rare), ask user to solve it (must be headful)
        if "captcha" in driver.page_source.lower() and not headful:
            # In headless you can't solve it; return error immediately.
            return -1, "error"

        # Type and search
        clear_and_type(first_name, shard)
        click_search_and_handle_continue(driver)

        # Handle "no records"
        got = handle_global_alert(driver, timeout=1)
        if got == "no_records":
            return 0, "no_records"

        # Pager read
        total = read_total_from_pager(driver)
        if total is not None:
            return total, "ok"

        # Fallback to visible rows (may undercount if virtualized)
        rows = driver.find_elements(By.CSS_SELECTOR, "table tbody tr")
        rows = [r for r in rows if r.is_displayed()]
        return len(rows), "pager_fallback_rowcount"

    except Exception:
        return -1, "error"
    finally:
        try:
            driver.quit()
        except Exception:
            pass

def main():
    parser = argparse.ArgumentParser(description="Get Ohio Registry count for a single shard.")
    parser.add_argument("--shard", required=True, help="Two-letter shard to search (e.g., Aa)")
    parser.add_argument("--headful", action="store_true", help="Show browser window (non-headless)")
    args = parser.parse_args()

    shard = args.shard.strip()
    if len(shard) == 2 and shard.isalpha():
        shard = shard[0].upper() + shard[1].lower()

    count, status = query_single_shard(shard, headful=args.headful)

    # Clean, single-line console output first (easy to parse):
    print(count)

    # Also a human-friendly line (stderr-like semantics would be nicer, but keep it simple):
    print(f"{shard} -> {count} ({status})")

if __name__ == "__main__":
    main()
