import time
import pandas as pd
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from webdriver_manager.chrome import ChromeDriverManager

# ============================
# MULTI-STATE CONFIG
# ============================
REGISTRY_CONFIG = {
    "ohio": {
        "url": "https://nurseaideregistry.odh.ohio.gov/Public/PublicNurseAideSearch",
        "iframe": True,  # ✅ Ohio needs iframe switching
        "search_field": {"by": By.ID, "value": "RegistryNumber"},
        "search_button": {"by": By.ID, "value": "btnSearch"},
        "popup_continue": {"by": By.ID, "value": "btnContinue", "timeout": 5},
        "results": {
            "name": {"by": By.ID, "value": "lblName"},
            "status": {"by": By.ID, "value": "lblStatus"},
            "expiration": {"by": By.ID, "value": "lblExpiration"}
        }
    },
    "virginia": {
        "url": "https://dhp.virginiainteractive.org/lookup/index",
        "iframe": False,
        "search_field": {"by": By.NAME, "value": "licenseNumber"},  # placeholder
        "search_button": {"by": By.XPATH, "value": "//button[@type='submit']"},
        "results": {
            "name": {"by": By.XPATH, "value": "//div[@id='result-name']"},
            "status": {"by": By.XPATH, "value": "//div[@id='result-status']"},
            "expiration": {"by": By.XPATH, "value": "//div[@id='result-expiration']"}
        }
    },
    "maryland": {
        "url": "https://license.mdbon.org/CNA/Home.asp",
        "iframe": False,
        "search_field": {"by": By.NAME, "value": "txtCNA"},  # placeholder
        "search_button": {"by": By.XPATH, "value": "//input[@value='Search']"},
        "results": {
            "name": {"by": By.XPATH, "value": "//span[@id='lblName']"},
            "status": {"by": By.XPATH, "value": "//span[@id='lblStatus']"},
            "expiration": {"by": By.XPATH, "value": "//span[@id='lblExpiration']"}
        }
    },
    "dc": {
        "url": "https://cna365.examroom.ai/registry/?StateCode=DC",
        "iframe": False,
        "search_field": {"by": By.ID, "value": "registryNum"},  # placeholder
        "search_button": {"by": By.XPATH, "value": "//button[contains(text(),'Search')]"},
        "results": {
            "name": {"by": By.XPATH, "value": "//div[@id='result-name']"},
            "status": {"by": By.XPATH, "value": "//div[@id='result-status']"},
            "expiration": {"by": By.XPATH, "value": "//div[@id='result-expiration']"}
        }
    }
}

# ============================
# CREATE SELENIUM DRIVER
# ============================
def create_driver():
    chrome_options = Options()
    chrome_options.add_argument("--headless")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    driver = webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=chrome_options)
    return driver

# ============================
# SINGLE LOOKUP WITH IFRAME + POPUP SUPPORT
# ============================
def run_lookup(state_key, registry_number, retries=2):
    cfg = REGISTRY_CONFIG[state_key]

    for attempt in range(retries):
        driver = None
        try:
            driver = create_driver()
            driver.get(cfg["url"])

            wait = WebDriverWait(driver, 15)

            # ✅ Switch into iframe if required
            if cfg.get("iframe", False):
                print("⏳ Waiting for iframe...")
                wait.until(EC.frame_to_be_available_and_switch_to_it((By.TAG_NAME, "iframe")))
                print("✅ Switched into iframe")

            # ✅ Wait for search field
            search_box = wait.until(
                EC.presence_of_element_located((cfg["search_field"]["by"], cfg["search_field"]["value"]))
            )
            search_box.clear()
            search_box.send_keys(registry_number)

            # ✅ Wait for search button
            search_btn = wait.until(
                EC.element_to_be_clickable((cfg["search_button"]["by"], cfg["search_button"]["value"]))
            )
            search_btn.click()
            print("✅ Clicked Search")

            # ✅ Popup handling if needed
            if "popup_continue" in cfg and cfg["popup_continue"]:
                popup_cfg = cfg["popup_continue"]
                try:
                    print("⏳ Waiting for disclaimer popup...")
                    WebDriverWait(driver, popup_cfg["timeout"]).until(
                        EC.element_to_be_clickable((popup_cfg["by"], popup_cfg["value"]))
                    )
                    driver.find_element(popup_cfg["by"], popup_cfg["value"]).click()
                    print("✅ Clicked Continue on popup")
                    time.sleep(2)
                except:
                    print("ℹ️ No popup detected or timeout reached, continuing...")

            # ✅ Wait a bit for results to load
            time.sleep(3)

            # ✅ Extract result fields
            results = {"registry_number": registry_number}
            for key, selector in cfg["results"].items():
                try:
                    results[key] = driver.find_element(selector["by"], selector["value"]).text.strip()
                except:
                    results[key] = "Not Found"

            driver.quit()
            return results  # ✅ success, exit retries

        except Exception as e:
            print(f"⚠️ Error attempt {attempt+1} for {registry_number}: {e}")
            time.sleep(3)
            if driver:
                driver.quit()

    # Failed after retries
    return {"registry_number": registry_number, "name": "Error", "status": "Error", "expiration": "Error"}

# ============================
# BATCH LOOKUP
# ============================
def batch_lookup(state_key, registry_list, output_file="nurse_aide_results.xlsx"):
    all_results = []

    for idx, reg_num in enumerate(registry_list, start=1):
        print(f"🔍 ({idx}/{len(registry_list)}) Looking up {reg_num}...")
        result = run_lookup(state_key, reg_num)
        all_results.append(result)
        time.sleep(2)  # slight delay to avoid hammering server

    # Save results to Excel
    df = pd.DataFrame(all_results)
    df.to_excel(output_file, index=False)
    print(f"✅ Saved results to {output_file}")

# ============================
# LOAD REGISTRY NUMBERS FROM CSV
# ============================
def load_registry_numbers_from_csv(csv_file, column_name="registry_number"):
    df = pd.read_csv(csv_file)
    return df[column_name].astype(str).tolist()

# ============================
# MAIN
# ============================
if __name__ == "__main__":
    # Option A: Hardcode test numbers
    registry_numbers = ["602486290423"]  # Replace with real Ohio numbers

    # Option B: Load from CSV
    # registry_numbers = load_registry_numbers_from_csv("registry_list.csv")

    # Choose the state (Ohio supports iframe+popup)
    state = "ohio"

    # Run batch lookup
    batch_lookup(state, registry_numbers, output_file=f"{state}_cna_results.xlsx")
