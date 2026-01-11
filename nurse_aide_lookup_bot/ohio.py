import time
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from webdriver_manager.chrome import ChromeDriverManager

TEST_REGISTRY_NUMBER = "602486290423"

def ohio_scrape_all_fields_fixed(registry_number):
    chrome_options = Options()
    chrome_options.add_argument("--headless")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")

    driver = webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=chrome_options)
    url = "https://nurseaideregistry.odh.ohio.gov/Public/PublicNurseAideSearch"
    print(f"🌐 Opening {url}")
    driver.get(url)

    wait = WebDriverWait(driver, 15)

    # ✅ Enter registry number
    search_box = wait.until(EC.presence_of_element_located((By.ID, "RegistryNumber")))
    search_box.clear()
    search_box.send_keys(registry_number)

    # ✅ Click Search
    search_btn = wait.until(EC.element_to_be_clickable((By.ID, "btPublicNurseAideSearch")))
    search_btn.click()
    print("✅ Clicked Search")

    # ✅ Handle popup
    try:
        continue_btn = wait.until(EC.element_to_be_clickable((By.ID, "btnContinue")))
        continue_btn.click()
        print("✅ Clicked Continue popup")
    except:
        print("ℹ️ No popup detected")

    # ✅ Wait for results to load
    time.sleep(3)

    # ✅ Scope searches to the results container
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

    print(f"✅ Result for {registry_number}:")
    for k, v in results.items():
        print(f"   {k}: {v}")

    driver.quit()
    return results

if __name__ == "__main__":
    ohio_scrape_all_fields_fixed(TEST_REGISTRY_NUMBER)
