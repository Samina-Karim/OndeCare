import time
import pandas as pd
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from webdriver_manager.chrome import ChromeDriverManager

# ========================================
# FIELD SCRAPER (scoped to result container)
# ========================================
def scrape_ohio_fields(driver):
    """Scrape all fields from the Ohio Nurse Aide details container."""
    container = driver.find_element(By.ID, "publicNurseAidedetails")

    def get_field(label_text):
        try:
            return container.find_element(
                By.XPATH, f".//label[normalize-space(text())='{label_text}']/following-sibling::span"
            ).text.strip()
        except:
            return "Not Found"

    return {
        "Registry Number": get_field("Registry Number:"),
        "Name": get_field("Name:"),
        "Last Known Employer": get_field("Last Known Employer:"),
        "Employer County": get_field("Employer County:"),
        "Original Approval Date": get_field("Original Approval Date:"),
        "Expires": get_field("Expires:"),
        "Eligible to Work": get_field("Eligible to Work:"),
        "Registry Status": get_field("Registry Status:")
    }

# ========================================
# SINGLE LOOKUP ATTEMPT
# ========================================
def ohio_lookup_single_run(registry_number):
    """Single run of Ohio lookup (used internally by retry wrapper)."""
    chrome_options = Options()
    chrome_options.add_argument("--headless")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")

    driver = webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=chrome_options)
    url = "https://nurseaideregistry.odh.ohio.gov/Public/PublicNurseAideSearch"
    wait = WebDriverWait(driver, 20)

    try:
        driver.get(url)

        # ✅ Enter registry number
        search_box = wait.until(EC.presence_of_element_located((By.ID, "RegistryNumber")))
        search_box.clear()
        search_box.send_keys(registry_number)

        # ✅ Click Search
        search_btn = wait.until(EC.element_to_be_clickable((By.ID, "btPublicNurseAideSearch")))
        search_btn.click()

        # ✅ Handle popup
        try:
            continue_btn = wait.until(EC.element_to_be_clickable((By.ID, "btnContinue")))
            continue_btn.click()
        except:
            pass

        # ✅ Wait for result container
        try:
            wait.until(EC.presence_of_element_located((By.ID, "publicNurseAidedetails")))
        except:
            print("   ⚠️ Result container not found.")
            driver.quit()
            return {
                "Registry Number": registry_number,
                "Name": "Error",
                "Last Known Employer": "Error",
                "Employer County": "Error",
                "Original Approval Date": "Error",
                "Expires": "Error",
                "Eligible to Work": "Error",
                "Registry Status": "Error"
            }

        # ✅ Scrape result fields
        result = scrape_ohio_fields(driver)
        driver.quit()

        # If name is empty, treat as error
        if result["Name"] == "Not Found":
            result["Name"] = "Error"

        return result

    except Exception as e:
        print(f"   ❌ Exception: {e}")
        driver.quit()
        return {
            "Registry Number": registry_number,
            "Name": "Error",
            "Last Known Employer": "Error",
            "Employer County": "Error",
            "Original Approval Date": "Error",
            "Expires": "Error",
            "Eligible to Work": "Error",
            "Registry Status": "Error"
        }

# ========================================
# LOOKUP WITH RETRY WRAPPER
# ========================================
def ohio_lookup_with_retry(registry_number, retries=3):
    """Lookup a registry number with retry logic for Ohio."""
    for attempt in range(1, retries + 1):
        print(f"   Attempt {attempt}/{retries} for {registry_number}...")
        result = ohio_lookup_single_run(registry_number)

        # ✅ If we got a valid name (not 'Error'), return it immediately
        if result["Name"] != "Error":
            return result

        print("   ⚠️ Got Error, retrying...")
        time.sleep(2)  # small pause before retry

    # If all retries failed → return last result
    return result

# ========================================
# BATCH LOOKUP FROM CSV
# ========================================
def ohio_batch_lookup(csv_file, output_excel="ohio_results.xlsx", retries=3):
    # Load CSV
    df = pd.read_csv(csv_file)
    registry_numbers = df['registry_number'].astype(str).tolist()

    all_results = []
    for idx, reg_num in enumerate(registry_numbers, start=1):
        print(f"🔍 ({idx}/{len(registry_numbers)}) Looking up {reg_num}...")
        result = ohio_lookup_with_retry(reg_num, retries=retries)
        all_results.append(result)
        time.sleep(2)  # throttle between lookups

    # Save to Excel
    results_df = pd.DataFrame(all_results)
    results_df.to_excel(output_excel, index=False)
    print(f"✅ Saved all results to {output_excel}")

# ========================================
# MAIN
# ========================================
if __name__ == "__main__":
    # Example CSV file (must have column: registry_number)
    csv_file = "registry_list.csv"  # <-- your CSV with registry numbers
    ohio_batch_lookup(csv_file, output_excel="ohio_cna_results.xlsx", retries=3)

