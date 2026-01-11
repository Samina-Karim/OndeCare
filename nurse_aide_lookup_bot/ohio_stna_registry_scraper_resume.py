import time
import csv
import os
import random
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from webdriver_manager.chrome import ChromeDriverManager

# ========================================
# CONFIG
# ========================================
BASE_URL = "https://nurseaideregistry.odh.ohio.gov/Public/PublicNurseAideSearch"
OUTPUT_FILE = "ohio_registry_numbers.csv"
ALPHABET = list("A")
#ALPHABET = list("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
WAIT_TIME = 15  # seconds max for Selenium waits
MIN_DELAY = 3   # min random delay
MAX_DELAY = 7   # max random delay

# ========================================
# SETUP DRIVER
# ========================================
chrome_options = Options()
chrome_options.add_argument("--headless=new")
chrome_options.add_argument("--disable-gpu")
chrome_options.add_argument("--no-sandbox")

driver = webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=chrome_options)
wait = WebDriverWait(driver, WAIT_TIME)

# ========================================
# LOAD COMPLETED LETTERS (Auto-resume)
# ========================================
completed_letters = set()
if os.path.exists(OUTPUT_FILE):
    with open(OUTPUT_FILE, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            completed_letters.add(row["FirstLetter"])
else:
    # Create CSV with headers if file doesn't exist
    with open(OUTPUT_FILE, mode="w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["FirstLetter", "Name", "RegistryNumber"])

# ========================================
# RANDOM HUMAN-LIKE DELAY
# ========================================
def human_delay(base=None):
    delay = base if base else random.uniform(MIN_DELAY, MAX_DELAY)
    time.sleep(delay)

# ========================================
# SCRAPE ONE LETTER
# ========================================
def scrape_letter(letter):
    print(f"\n🔎 Searching first names starting with '{letter}'...")

    driver.get(BASE_URL)

    # ✅ Wait for First Name field
    try:
        first_name_field = wait.until(EC.presence_of_element_located((By.ID, "FirstName")))
    except:
        print(f"⚠️ Could not find FirstName field for {letter}, skipping...")
        return

    first_name_field.clear()
    first_name_field.send_keys(letter)

    # ✅ Click Search
    try:
        search_btn = wait.until(EC.element_to_be_clickable((By.ID, "btPublicNurseAideSearch")))
        search_btn.click()
    except:
        print(f"⚠️ Could not find Search button for {letter}, skipping...")
        return

    # ✅ Handle popup if it appears
    try:
        continue_btn = wait.until(EC.element_to_be_clickable((By.ID, "btnContinue")))
        continue_btn.click()
    except:
        pass  # no popup

    human_delay()  # small wait before parsing

    total_for_letter = 0

    while True:
        # ✅ Wait for result rows
        try:
            wait.until(EC.presence_of_all_elements_located((By.CSS_SELECTOR, "tr.k-master-row")))
        except:
            print(f"⚠️ No results for letter {letter}")
            break

        # ✅ Get all rows for this page
        rows = driver.find_elements(By.CSS_SELECTOR, "tr.k-master-row")
        results = []

        for row in rows:
            try:
                registry_num = row.find_element(By.CSS_SELECTOR, "td[data-field='RegistryNumber']").text.strip()
                name = row.find_element(By.CSS_SELECTOR, "td[data-field='Name']").text.strip()
                if registry_num:
                    results.append((letter, name, registry_num))
            except:
                continue

        # ✅ Save immediately to CSV
        with open(OUTPUT_FILE, mode="a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerows(results)

        total_for_letter += len(results)
        print(f"   📄 Page collected {len(results)} records (running total: {total_for_letter})")

        # ✅ PAGINATION FIX: Kendo UI next page
        try:
            next_btn = driver.find_element(By.CSS_SELECTOR, "a[aria-label='Go to the next page']")
            next_classes = next_btn.get_attribute("class").lower()

            if "k-state-disabled" in next_classes or "k-disabled" in next_classes:
                break  # last page

            # Click next page
            next_btn.click()
            human_delay()  # wait for next page load
        except:
            # No next button → last page
            break

    print(f"✅ Finished letter {letter}: {total_for_letter} total records collected.")

# ========================================
# MAIN LOOP WITH AUTO-RESUME
# ========================================
for letter in ALPHABET:
    if letter in completed_letters:
        print(f"⏩ Skipping '{letter}' (already scraped)")
        continue

    scrape_letter(letter)
    # ✅ Randomized delay between letters
    human_delay()

driver.quit()
print(f"\n🎉 Scraping complete! All records saved to {OUTPUT_FILE}")
