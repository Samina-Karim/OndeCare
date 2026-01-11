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
# OHIO FIELD SCRAPER
# ============================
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

    # ✅ Extract fields with exact label match
    results = {
        "Registry Number": get_field("Registry Number:"),
        "Name": get_field("Name:"),
        "Last Known Employer": get_field("Last Known Employer:"),
        "Employer County": get_field("Employer County:"),
        "Original Approval Date": get_field("Original Approval Date:"),
        "Expires": get_field("Expires:"),
        "Eligible to Work": get_field("Eligible to Work:"),
        "Registry Status": get_field("Registry Status:")
    }

    return results


# ============================
# SINGLE LOOKUP
# ============================
def ohio_lookup(registry_number):
    chrome_options = Options()
    chrome_options.add_argument("--headless")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")

    driver = webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=chrome_options)
    url = "https://nurseaideregistry.odh.ohio.gov/Public/PublicNurseAideSearch"
    wait = WebDriverWait(driver, 15)

    try:
        print(f"🌐 Opening {url}")
        driver.get(url)

        # ✅ Enter registry number
        search_box = wait.until(EC.presence_of_element_located((By.ID, "RegistryNumber")))
        search_box.clear()
        search_box.send_keys(registry_number)

        # ✅ Click Search
        search_btn = wait.until(EC.element_to_be_clickable((By.ID, "btPublicNurseAideSearch")))
        search_btn.click()
        print("✅ Clicked Search")

        # ✅ Handle popup if it appears
        try:
            continue_btn = wait.until(EC.element_to_be_clickable((By.ID, "btnContinue")))
            continue_btn.click()
            print("✅ Clicked Continue popup")
        except:
            print("ℹ️ No popup detected")

        # ✅ Wait for results to load
        time.sleep(3)

        # ✅ Scrape fields
        results = scrape_ohio_fields(driver)
        driver.quit()
        print(f"✅ Finished {registry_number}")
        return results

    except Exception as e:
        print(f"⚠️ Error for {registry_number}: {e}")
        driver.quit()
        # Return empty fields with the registry number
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


# ============================
# BATCH LOOKUP FROM CSV
# ============================
def ohio_batch_lookup(csv_file, output_excel="ohio_results.xlsx"):
    # Load CSV
    df = pd.read_csv(csv_file)
    registry_numbers = df['registry_number'].astype(str).tolist()

    all_results = []
    for idx, reg_num in enumerate(registry_numbers, start=1):
        print(f"🔍 ({idx}/{len(registry_numbers)}) Looking up {reg_num}...")
        result = ohio_lookup(reg_num)
        all_results.append(result)
        time.sleep(2)  # avoid hammering server

    # Save to Excel
    results_df = pd.DataFrame(all_results)
    results_df.to_excel(output_excel, index=False)
    print(f"✅ Saved all results to {output_excel}")


# ============================
# MAIN
# ============================
if __name__ == "__main__":
    # Example CSV file name (should have column `registry_number`)
    csv_file = "registry_list.csv"  # <-- put your CSV name here
    ohio_batch_lookup(csv_file, output_excel="ohio_cna_results.xlsx")
