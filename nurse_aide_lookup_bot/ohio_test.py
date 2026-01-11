import time
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from webdriver_manager.chrome import ChromeDriverManager

TEST_REGISTRY_NUMBER = "602486290423"

def ohio_test_scrape_result(registry_number):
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
    search_box = wait.until(
        EC.presence_of_element_located((By.ID, "RegistryNumber"))
    )
    search_box.clear()
    search_box.send_keys(registry_number)

    # ✅ Click Search
    search_btn = wait.until(
        EC.element_to_be_clickable((By.ID, "btPublicNurseAideSearch"))
    )
    search_btn.click()
    print("✅ Clicked Search")

    # ✅ Handle optional popup
    try:
        continue_btn = wait.until(EC.element_to_be_clickable((By.ID, "btnContinue")))
        continue_btn.click()
        print("✅ Clicked Continue popup")
    except:
        print("ℹ️ No popup detected")

    # ✅ Wait for result fields to load
    time.sleep(3)

    # ✅ Extract result fields
    try:
        name = driver.find_element(By.ID, "lblName").text.strip()
        status = driver.find_element(By.ID, "lblStatus").text.strip()
        expiration = driver.find_element(By.ID, "lblExpiration").text.strip()

        print(f"✅ Result for {registry_number}:")
        print(f"   Name: {name}")
       # print(f"   Status: {status}")
       # print(f"   Expiration: {expiration}")
    except:
        print(f"⚠️ Could not find result fields for {registry_number}")

    driver.quit()

if __name__ == "__main__":
    ohio_test_scrape_result(TEST_REGISTRY_NUMBER)
