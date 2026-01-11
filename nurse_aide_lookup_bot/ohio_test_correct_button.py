import time
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from webdriver_manager.chrome import ChromeDriverManager

TEST_REGISTRY_NUMBER = "602486290423"

def ohio_test_correct_button(registry_number):
    chrome_options = Options()
    chrome_options.add_argument("--headless")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")

    driver = webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=chrome_options)

    url = "https://nurseaideregistry.odh.ohio.gov/Public/PublicNurseAideSearch"
    print(f"🌐 Opening {url}")
    driver.get(url)

    wait = WebDriverWait(driver, 15)

    # ✅ Wait for RegistryNumber field
    print("⏳ Waiting for RegistryNumber field...")
    search_box = wait.until(
        EC.presence_of_element_located((By.ID, "RegistryNumber"))
    )
    search_box.clear()
    search_box.send_keys(registry_number)

    # ✅ Wait for correct Search button
    print("⏳ Waiting for Search button...")
    search_btn = wait.until(
        EC.element_to_be_clickable((By.ID, "btPublicNurseAideSearch"))
    )
    search_btn.click()
    print("✅ Clicked Search")

    # ✅ Wait for popup (btnContinue)
    try:
        print("⏳ Waiting for Continue popup...")
        continue_btn = wait.until(EC.element_to_be_clickable((By.ID, "btnContinue")))
        continue_btn.click()
        print("✅ Clicked Continue popup")
    except:
        print("ℹ️ No popup detected")

    time.sleep(3)
    print("📄 Page Title After Search:", driver.title)
    driver.quit()

if __name__ == "__main__":
    ohio_test_correct_button(TEST_REGISTRY_NUMBER)
