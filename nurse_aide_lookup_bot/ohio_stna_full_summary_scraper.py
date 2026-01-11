import time
import csv
import os
import math
import random
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait, Select
from selenium.webdriver.support import expected_conditions as EC
from webdriver_manager.chrome import ChromeDriverManager
from tqdm import tqdm

# ========================================
# CONFIG
# ========================================
BASE_URL = "https://nurseaideregistry.odh.ohio.gov/Public/PublicNurseAideSearch"
OUTPUT_FILE = "ohio_registry_numbers.csv"
SUMMARY_FILE = "ohio_letter_summary.csv"
#ALPHABET = list("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
ALPHABET = list("AA")
WAIT_TIME = 30  # seconds max for Selenium waits
MIN_DELAY = 2   # min random delay
MAX_DELAY = 5   # max random delay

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

# Stats storage
letter_stats = []

# ========================================
# RANDOM HUMAN-LIKE DELAY
# ========================================
def human_delay(base=None):
    delay = base if base else random.uniform(MIN_DELAY, MAX_DELAY)
    time.sleep(delay)

# ========================================
# PARSE TOTAL ITEMS
# ========================================
def get_total_items():
    try:
        pager_info = driver.find_element(By.CSS_SELECTOR, "span.k-pager-info.k-label").text
        # Example: "1 – 200 of 48005 items"
        total_str = pager_info.split("of")[-1].replace("items", "").strip()
        return int(total_str)
    except:
        return None

# ========================================
# SCRAPE ONE LETTER
# ========================================
def scrape_letter(letter):
    print(f"\n🔎 Searching first names starting with '{letter}'...")

    driver.get(BASE_URL)

    # ✅ Wait for First Name field
    first_name_field = wait.until(EC.presence_of_element_located((By.ID, "FirstName")))
    first_name_field.clear()
    first_name_field.send_keys(letter)

    # ✅ Click Search
    search_btn = wait.until(EC.element_to_be_clickable((By.ID, "btPublicNurseAideSearch")))
    search_btn.click()

    # ✅ Handle popup if it appears
    try:
        continue_btn = wait.until(EC.element_to_be_clickable((By.ID, "btnContinue")))
        continue_btn.click()
    except:
        pass  # no popup

    # ✅ Wait for first result rows (default 20)
    wait.until(EC.presence_of_all_elements_located((By.CSS_SELECTOR, "tr.k-master-row")))
    print("✅ First page loaded with default 20 items")

    # ✅ Now set items per page = 200 AFTER first page loads
    try:
        dropdown = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-role='dropdownlist']")))
        Select(dropdown).select_by_value("200")
        print("✅ Changed items per page to 200")
        # Wait for reload
        wait.until(EC.presence_of_all_elements_located((By.CSS_SELECTOR, "tr.k-master-row")))
        human_delay()
    except:
        print("⚠️ Could not set items per page, sticking with 20")

    # ✅ Now read total count AFTER setting 200/page
    total_items = get_total_items()
    if total_items:
        total_pages = math.ceil(total_items / 200)
        print(f"📊 Total records for '{letter}': {total_items} → ~{total_pages} pages")
    else:
        total_pages = None
        print(f"⚠️ Could not read total items for '{letter}', will scrape until pagination ends.")

    # ✅ Now scrape + paginate
    total_for_letter = 0
    pages_scraped = 0

    # ✅ Create tqdm progress bar for this letter
    progress_bar = tqdm(total=total_pages if total_pages else 0, desc=f"Pages for '{letter}'", unit="page")

    while True:
        # ✅ Grab all rows for this page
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

        # ✅ Save immediately
        with open(OUTPUT_FILE, mode="a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerows(results)

        total_for_letter += len(results)
        pages_scraped += 1
        progress_bar.update(1)
        progress_bar.set_postfix({"records": total_for_letter})

        # ✅ Pagination
        try:
            next_btn = driver.find_element(By.CSS_SELECTOR, "a[aria-label='Go to the next page']")
            next_classes = next_btn.get_attribute("class").lower()

            if "k-state-disabled" in next_classes or "k-disabled" in next_classes:
                break  # last page

            next_btn.click()
            # Wait for new rows
            wait.until(EC.presence_of_all_elements_located((By.CSS_SELECTOR, "tr.k-master-row")))
            human_delay()
        except:
            break

    progress_bar.close()
    print(f"✅ Finished letter {letter}: {total_for_letter} total records ({pages_scraped} pages)")
    letter_stats.append({
        "Letter": letter,
        "TotalRecords": total_for_letter,
        "PagesScraped": pages_scraped,
        "EstimatedTotalPages": total_pages if total_pages else "Unknown"
    })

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

# ========================================
# SAVE SUMMARY CSV + PRINT GLOBAL TOTAL
# ========================================
if letter_stats:
    # Save summary
    with open(SUMMARY_FILE, mode="w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["Letter", "TotalRecords", "PagesScraped", "EstimatedTotalPages"])
        writer.writeheader()
        writer.writerows(letter_stats)

    # Compute global totals
    total_letters_done = len(letter_stats)
    total_records_all = sum(item["TotalRecords"] for item in letter_stats)
    total_pages_all = sum(item["PagesScraped"] for item in letter_stats)

    print("\n🎉 Scraping complete!")
    print(f"✅ Total letters scraped: {total_letters_done}")
    print(f"✅ Total records scraped: {total_records_all}")
    print(f"✅ Total pages scraped: {total_pages_all}")
    print(f"📄 Detailed per-letter stats saved to {SUMMARY_FILE}")
else:
    print("\n⚠️ No letters were scraped. Check configuration.")
