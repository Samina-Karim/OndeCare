import time
import pandas as pd
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from webdriver_manager.chrome import ChromeDriverManager

# ============================
# CONFIG FOR MULTIPLE STATES
# ============================
REGISTRY_CONFIG = {
    "ohio": {
        "url": "https://nurseaideregistry.odh.ohio.gov/Public/PublicNurseAideSearch",
        "search_field": {"by": By.ID, "value": "RegistryNumber"},
        "search_button": {"by": By.ID, "value": "btnSearch"},
        "results": {
            "name": {"by": By.ID, "value": "lblName"},
           # "status": {"by": By.ID, "value": "lblStatus"},
           # "expiration": {"by": By.ID, "value": "lblExpiration"} 
        }
    },
    "virginia": {
        "url": "https://dhp.virginiainteractive.org/lookup/index",
        # You will need to inspect Virginia's site and update the selectors:
        "search_field": {"by": By.NAME, "value": "licenseNumber"},
        "search_button": {"by": By.XPATH, "value": "//button[@type='submit']"},
        "results": {
            "name": {"by": By.XPATH, "value": "//div[@id='result-name']"},
            "status": {"by": By.XPATH, "value": "//div[@id='result-status']"},
            "expiration": {"by": By.XPATH, "value": "//div[@id='result-expiration']"}
        }
    },
    # Add MD and DC later once inspected
}

# ============================
# SELENIUM DRIVER FACTORY
# ============================
def create_driver():
    chrome_options = Options()
    chrome_options.add_argument("--headless")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    driver = webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=chrome_options)
    return driver

# ============================
# SINGLE LOOKUP WITH RETRY
# ============================
def run_lookup(state_key, registry_number, retries=2):
    cfg = REGISTRY_CONFIG[state_key]

    for attempt in range(retries):
        try:
            driver = create_driver()
            driver.get(cfg["url"])
            time.sleep(3)

            # Fill search field
            driver.find_element(cfg["search_field"]["by"], cfg["search_field"]["value"]).clear()
            driver.find_element(cfg["search_field"]["by"], cfg["search_field"]["value"]).send_keys(registry_number)

            # Click search
            driver.find_element(cfg["search_button"]["by"], cfg["search_button"]["value"]).click()
            time.sleep(5)

            # Extract fields
            results = {"registry_number": registry_number}
            for key, selector in cfg["results"].items():
                try:
                    results[key] = driver.find_element(selector["by"], selector["value"]).text.strip()
                except:
                    results[key] = "Not Found"

            driver.quit()
            return results  # success → return immediately

        except Exception as e:
            print(f"⚠️ Error on attempt {attempt+1} for {registry_number}: {e}")
            time.sleep(3)  # wait before retry
            driver.quit()

    # If all retries failed
  #  return {"registry_number": registry_number, "name": "Error", "status": "Error", "expiration": "Error"}
    return {"registry_number": registry_number, "name": "Error"}

# ============================
# BATCH LOOKUP FROM CSV OR LIST
# ============================
def batch_lookup(state_key, registry_list, output_file="nurse_aide_results.xlsx"):
    all_results = []

    for idx, reg_num in enumerate(registry_list, start=1):
        print(f"🔍 ({idx}/{len(registry_list)}) Looking up {reg_num}...")
        result = run_lookup(state_key, reg_num)
        all_results.append(result)
        time.sleep(2)  # slow down to avoid server blocking

    # Export results to Excel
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
# MAIN EXECUTION
# ============================
if __name__ == "__main__":
    # OPTION 1: Load registry numbers manually
    # registry_numbers = ["123456", "654321", "789012"]

    # OPTION 2: Load from CSV
    # CSV should have a column named "registry_number"
    registry_numbers = load_registry_numbers_from_csv("registry_list.csv")

    # Choose the state you’re scraping (must be configured in REGISTRY_CONFIG)
    state = "ohio"  # or "virginia" later

    # Run the batch lookup
    batch_lookup(state, registry_numbers, output_file=f"{state}_cna_results.xlsx")
