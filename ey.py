"""
EY Yello job board scraper  (Genpact scraper maathiri settings / resume / retry-oda)

Setup (oru thadava):
    pip install playwright pandas python-dateutil
    playwright install chromium

Run:  python job.py
Output: ey_india_jobs.csv  (script irukkura same folder-la)
"""
import csv
import os
import re
import time
import random
from datetime import datetime, timedelta
from urllib.parse import urljoin

from dateutil import parser as dateparser
from playwright.sync_api import sync_playwright

# ---------------- SETTINGS ----------------
BOARD_URL = "https://eyglobal.yello.co/job_boards/c1riT--B2O-KySgYWsZO1Q?locale=en"
BASE = os.path.dirname(os.path.abspath(__file__))
OUTPUT_FILE = os.path.join(BASE, "ey_job.csv")

LAST_N_DAYS = 365      # None = date filter illa, ellaa jobs-um. Number kudutha (e.g. 60) andha naal-kullae post aana jobs mattum
PAGE_DELAY = 2          # ovvoru job page-ukkum idaiyila wait (seconds). Block aana 4-5 aakkunga
INDIA_ONLY = True       # India jobs mattum venum na True, ellaa country venum na False
# Location-la idhula edhaavadhu irundha mattum edukkum ([] na ellaa India cities-um)
LOCATION_KEYWORDS = []   # e.g. ["bengaluru", "bangalore"] na Bengaluru jobs mattum
# Job title-la idhula edhaavadhu irundha mattum edukkum ([] na title filter illa)
TITLE_KEYWORDS = []     # e.g. ["data engineer", "data analyst", "business analyst"]
RESUME = True           # True na CSV-la munnaadi save aana jobs-ai thirumba edukkaadhu
MAX_RETRIES = 3         # oru job page fail aana ethanai thadava thirumba try pannanum
HEADLESS = True         # False na browser-ai paakkalaam
# ------------------------------------------

# CSV column-gal (order idhu thaan)
FIELDS = ["Job Name", "Job Location", "Posted Day", "Skills", "Qualification",
          "Job ID", "Job Description", "Job Link"]

INDIA_WORDS = [
    "india", "bengaluru", "bangalore", "hyderabad", "chennai", "mumbai", "pune",
    "kolkata", "delhi", "gurgaon", "gurugram", "noida", "kochi", "cochin",
    "trivandrum", "thiruvananthapuram", "ahmedabad", "coimbatore", "jaipur",
    "chandigarh", "mysore", "mysuru", "nagpur", "indore", "bhubaneswar",
    "vadodara", "lucknow", "kanchipuram", "thane", "navi mumbai",
]

# job page-la varra headings (section-ai pirikka use aagum)
HEADINGS = [
    "job description", "description", "the opportunity", "your key responsibilities",
    "responsibilities", "key responsibilities", "requirements", "qualifications",
    "qualification", "skills and attributes", "skills and attributes for success",
    "skills", "required skills", "what we look for", "to qualify for the role you must have",
    "ideally, you will also have", "education", "experience", "what we offer",
    "about ey", "what working at ey offers", "apply", "location", "job id", "posted",
    "ideally, you'll also have", "ey | building a better working world",
]


def norm(s):
    """Heading compare panna: small letters, punctuation neekki (comma, apostrophe ellaam)."""
    return re.sub(r"\s+", " ", re.sub(r"[^a-z ]", " ", (s or "").lower())).strip()


HEADINGS_N = {norm(h) for h in HEADINGS}

# Description indha rendu line-la edhu mudhal-la varudho adhula irundhu aarambikkum:
#   "Responsibilities:"  allathu  "Your career in Consulting can span across ..."
DESC_START_RE = re.compile(r"^(responsibilities\b|your career in\b)", re.I)
# Description inga mudiyum (Skills / Qualification / offer heading vandha)
DESC_STOP_N = {norm(h) for h in [
    "skills and attributes for success", "skills and attributes", "skills", "required skills",
    "to qualify for the role you must have", "qualifications", "qualification", "education",
    "what we look for", "ideally, you'll also have", "what we offer",
    "what working at ey offers", "about ey", "ey | building a better working world", "apply",
]}


def get_description(lines):
    """'Responsibilities:' / 'Your career in ...' line-la irundhu (adhu ulla) Skills/Qualification heading varaikkum."""
    start = next((i for i, l in enumerate(lines) if DESC_START_RE.match(l)), None)
    if start is None:
        return ""
    out = []
    for line in lines[start:]:
        if out and norm(line) in DESC_STOP_N:
            break
        out.append(line.strip())
    return clean(" ".join(out))[:32000]


# ---------------- Text helpers ----------------
def clean_location(loc):
    """'IND-Bengaluru' -> 'Bengaluru' (munnaadi irukkura IND- neekkidum)."""
    return re.sub(r"^\s*IND\s*-\s*", "", loc or "", flags=re.I).strip()


def clean(s):
    return re.sub(r"\s+", " ", s or "").strip()


def is_india(text):
    t = (text or "").lower()
    if re.search(r"\bindia\b", t) or re.match(r"\s*ind\s*-", t):   # "IND-Bengaluru" format-um
        return True
    if any(w in t for w in INDIA_WORDS if w != "india"):
        return True
    return bool(re.search(r"\bIN\b", text or ""))        # country code "IN"


def get_after_label(lines, labels):
    """'Label: value' (same line) allathu 'Label' pinnaadi next line value-ai edukkum."""
    for i, line in enumerate(lines):
        low = line.lower().strip()
        for lab in labels:
            if low == lab or low == lab + ":":
                for nxt in lines[i + 1:i + 3]:
                    if nxt.strip():
                        return clean(nxt)
            m = re.match(rf"^{re.escape(lab)}\s*[:\-]\s*(.+)$", line.strip(), re.I)
            if m:
                return clean(m.group(1))
    return ""


def get_section(lines, start_names):
    """Heading-la irundhu adutha heading varaikkum ulla lines-ai edukkum."""
    starts = {norm(n) for n in start_names}
    out, capturing = [], False
    for line in lines:
        low = norm(line)
        if not capturing:
            if low in starts:
                capturing = True
            continue
        if low in HEADINGS_N and low not in starts:
            break
        out.append(line.strip())
    return clean(" ".join(out))[:32000]       # Excel cell limit


def parse_posted(text):
    """Posted date-ai datetime-aa kudukkum. Puriyala na None."""
    t = text.lower()
    if "today" in t or "just now" in t:
        return datetime.now()
    if "yesterday" in t:
        return datetime.now() - timedelta(days=1)
    m = re.search(r"(\d+)\s*(hour|day|week|month)s?\s*ago", t)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        days = {"hour": 0, "day": n, "week": n * 7, "month": n * 30}[unit]
        return datetime.now() - timedelta(days=days)
    m = re.search(r"posted[^\n]{0,15}?(\d{1,2}[ /\-][A-Za-z0-9]{1,9}[ /\-,]+\d{2,4}"
                  r"|[A-Za-z]{3,9}\.? \d{1,2},? \d{4})", text, re.I)
    if m:
        try:
            return dateparser.parse(m.group(1), dayfirst=False)
        except Exception:
            return None
    return None


def polite_sleep():
    """Fixed delay + konjam random jitter (bot maathiri theriyaadhu)."""
    time.sleep(PAGE_DELAY + random.uniform(0, 1.5))


# ---------------- Saving / resume ----------------
def migrate_header():
    """Pazhaya CSV-oda columns maariyirundha (e.g. Posted Date neekkina), pudhu columns-ku rewrite pannum."""
    if not os.path.exists(OUTPUT_FILE):
        return
    with open(OUTPUT_FILE, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames == FIELDS:
            return
        old_rows = list(reader)
    with open(OUTPUT_FILE, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore", restval="")
        writer.writeheader()
        writer.writerows(old_rows)


def save_rows(rows):
    """Rows-ai CSV-la append pannum. Excel-la open-la irundha close panna sollum."""
    if not rows:
        return
    for _ in range(10):
        try:
            migrate_header()
            file_exists = os.path.exists(OUTPUT_FILE)
            with open(OUTPUT_FILE, "a", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
                if not file_exists:
                    writer.writeheader()
                writer.writerows(rows)
            return
        except PermissionError:
            print(f"  '{OUTPUT_FILE}' vera app-la (Excel/VS Code) open-la irukku. "
                  f"Close pannunga, 15 sec-la thirumba try pannuren...")
            time.sleep(15)
    raise RuntimeError("CSV-ai save panna mudiyala. File-ai close panni thirumba run pannunga.")


def load_seen():
    """CSV-la munnaadi save aana job links + job IDs."""
    seen_links, seen_ids = set(), set()
    if os.path.exists(OUTPUT_FILE):
        try:
            with open(OUTPUT_FILE, encoding="utf-8-sig", newline="") as f:
                for r in csv.DictReader(f):
                    if r.get("Job Link"):
                        seen_links.add(r["Job Link"])
                    if r.get("Job ID"):
                        seen_ids.add(r["Job ID"])
        except Exception:
            pass
    return seen_links, seen_ids


# ---------------- Scraping ----------------
MONTHS = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"
# Link-oda row text-ai edukkum (adhula "May 14" maathiri listed date irukkum)
ROW_JS = """el => { let n = el;
  for (let i = 0; i < 6 && n; i++) {
    const t = n.innerText || "";
    if (t.length < 600 && /\\b(%s)[a-z]*\\.? +\\d{1,2}\\b/.test(t)) return t;
    n = n.parentElement;
  }
  return ""; }""" % MONTHS


def parse_listed_date(text):
    """Board list-la 'May 14' / 'Sep 25' maathiri varra date -> datetime (year illa, so ippo irukkura year)."""
    m = re.search(rf"\b({MONTHS})[a-z]*\.?\s+(\d{{1,2}})\b", text or "", re.I)
    if not m:
        return None
    try:
        now = datetime.now()
        d = datetime.strptime(f"{m.group(1).title()} {int(m.group(2))} {now.year}", "%b %d %Y")
        if d > now + timedelta(days=1):          # future date na, pona varusham
            d = d.replace(year=now.year - 1)
        return d
    except ValueError:
        return None


def apply_india_filter(page):
    """Board-la Country/Region -> India tick pannum. Fail aanaalum script nirkkaadhu."""
    try:
        hdr = page.get_by_text("Country/Region", exact=True).first
        box = hdr.locator("xpath=ancestor::*[.//input][1]")
        if not box.locator("input").first.is_visible():
            hdr.click()
            time.sleep(1)
            box = hdr.locator("xpath=ancestor::*[.//input][1]")
        box.locator("input").first.fill("India")
        time.sleep(1.5)
        box.get_by_text("India", exact=True).first.click()
        page.wait_for_load_state("networkidle")
        time.sleep(3)
        print("  Board-la India filter set aayiduchu.")
        return True
    except Exception as e:
        print(f"  Board-la India filter set aagala ({type(e).__name__}) - ellaa jobs-aiyum paathu filter pannuren.")
        return False


def collect_links(page):
    """{job link: board-la listed date} kudukkum."""
    page.goto(BOARD_URL, wait_until="networkidle", timeout=90000)
    time.sleep(3)
    if INDIA_ONLY:
        apply_india_filter(page)

    links, stale_rounds = {}, 0
    while stale_rounds < 3:
        before = len(links)
        for a in page.query_selector_all("a[href]"):
            full = urljoin(page.url, a.get_attribute("href") or "")
            if re.search(r"/jobs?/", full) and "yello.co" in full:
                key = full.split("#")[0]
                if links.get(key) is None:
                    try:
                        links[key] = parse_listed_date(a.evaluate(ROW_JS))
                    except Exception:
                        links[key] = None

        # "load more" / "next" button irundha click pannum
        clicked = False
        for sel in ["button:has-text('Load more')", "button:has-text('Show more')",
                    "a:has-text('Load more')", "a:has-text('Next')",
                    "button:has-text('Next')", "[aria-label='Next']", "li.next a"]:
            try:
                el = page.query_selector(sel)
                if el and el.is_visible() and el.is_enabled():
                    el.click()
                    clicked = True
                    time.sleep(2.5)
                    break
            except Exception:
                pass

        if not clicked:
            page.mouse.wheel(0, 20000)       # infinite scroll
            time.sleep(2)

        stale_rounds = stale_rounds + 1 if len(links) == before else 0
        print(f"links collected so far: {len(links)}")

    if not links:
        print("!! Job links onnum kidaikkala. Board page maariyirukkalaam - screenshot anuppunga.")
    return links


JOBID_RE = re.compile(r"^\d{5,9}$")


def parse_job(page, url, idx):
    page.goto(url, wait_until="networkidle", timeout=90000)
    time.sleep(1.5)
    body = page.inner_text("body")
    lines = [l.strip() for l in body.split("\n") if l.strip()]

    # Job page header: Title / Job ID (numbers) / Location (e.g. "IND-Bengaluru")
    title, job_id, location, body_lines = "", "", "", lines
    hdr = next((i for i, l in enumerate(lines[:60]) if JOBID_RE.match(l)), None)
    if hdr is not None:
        job_id = lines[hdr]
        title = lines[hdr - 1] if hdr > 0 else ""
        if hdr + 1 < len(lines) and len(lines[hdr + 1]) < 100:
            location = lines[hdr + 1]
        body_lines = lines[hdr + 2:]

    if not title:
        for sel in ["h1", "h2", "[class*='title']"]:
            el = page.query_selector(sel)
            if el:
                title = clean(el.inner_text())
                if title:
                    break
    if not job_id:
        job_id = get_after_label(lines, ["job id", "job number", "requisition id", "req id", "job req id"])
    if not job_id:
        job_id = url.split("?")[0].rstrip("/").split("/")[-1]       # last option: URL slug
    if not location:
        location = get_after_label(lines, ["location", "locations", "job location", "primary location"])

    # posted date: label irundha mattum (body-la "apply today" nu irukkum, adhai edukka koodaadhu)
    posted_raw = get_after_label(lines, ["posted", "date posted", "posted on"])
    posted = parse_posted(posted_raw) if posted_raw else None

    qualification = get_section(body_lines, ["qualification", "qualifications", "education",
                                             "to qualify for the role you must have"])
    skills = get_section(body_lines, ["skills", "required skills", "skills and attributes",
                                      "skills and attributes for success", "ideally, you'll also have"])
    description = get_description(body_lines) or get_section(
        body_lines, ["job description", "description", "the opportunity",
                     "your key responsibilities", "responsibilities"])
    if not description:
        description = clean(" ".join(body_lines))[:6000]

    return {
        "Job Name": title,
        "Job Location": clean_location(location),     # CSV-la "IND-" varaadhu
        "Skills": skills,
        "Qualification": qualification,
        "Job ID": job_id,
        "Job Description": description,
        "Job Link": url,
        "_posted": posted,
        "_loc_text": location or " ".join(lines[:40]),
    }


def parse_with_retry(page, url, idx):
    """Fail aana wait panni thirumba try pannum."""
    for attempt in range(MAX_RETRIES):
        try:
            return parse_job(page, url, idx)
        except Exception as e:
            wait = 10 * (attempt + 1)
            print(f"  error ({type(e).__name__}), {wait} sec wait pannitu thirumba try pannuren...")
            time.sleep(wait)
    print(f"  skip: {url}")
    return None


def scrape():
    cutoff = datetime.now() - timedelta(days=LAST_N_DAYS) if LAST_N_DAYS else None
    seen_links, seen_ids = (load_seen() if RESUME else (set(), set()))
    if RESUME:
        print(f"  Resume: {len(seen_links)} jobs already CSV-la irukku, avai skip pannuren.")

    saved = 0
    pending = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS)
        page = browser.new_page(viewport={"width": 1400, "height": 900})

        links = collect_links(page)                 # {url: board-la listed date}
        listed = [d for d in links.values() if d]
        in_range = [u for u, d in links.items() if cutoff is None or d is None or d >= cutoff]
        todo = [u for u in in_range if u not in seen_links]
        print(f"Total links: {len(links)}  |  date filter-ku pinnaadi: {len(in_range)}"
              f"  |  pudhusa edukkanum: {len(todo)}")
        if listed:
            print(f"  Board-la newest job: {max(listed):%Y-%m-%d}, oldest: {min(listed):%Y-%m-%d}")
        if links and not in_range:
            print(f"  Ellaa jobs-um {LAST_N_DAYS} naal-ku munnaadi post aanavai. "
                  f"LAST_N_DAYS-ai athigam pannunga (e.g. 365).")

        try:
            for i, url in enumerate(todo):
                row = parse_with_retry(page, url, i)
                if row is None:
                    continue

                page_posted = row.pop("_posted")
                posted = links.get(url) or page_posted          # board date thaan nambagamaanadhu
                loc_text = row.pop("_loc_text")
                # Posted Day = job post aana naal (YYYY-MM-DD)
                row["Posted Day"] = posted.strftime("%Y-%m-%d") if posted else ""

                keep = True
                if cutoff and posted and posted < cutoff:
                    keep = False                                  # last N days illa
                if keep and INDIA_ONLY and not is_india(loc_text):
                    keep = False
                if keep and LOCATION_KEYWORDS:
                    keep = any(k.lower() in loc_text.lower() for k in LOCATION_KEYWORDS)
                if keep and TITLE_KEYWORDS:
                    title = (row["Job Name"] or "").lower()
                    keep = any(k.lower() in title for k in TITLE_KEYWORDS)
                if keep and row["Job ID"] in seen_ids:
                    keep = False                                  # already save aachu

                if keep:
                    seen_ids.add(row["Job ID"])
                    pending.append(row)
                    saved += 1

                if (i + 1) % 10 == 0 or i + 1 == len(todo):
                    save_rows(pending)                            # 10 job-ukku oru thadava CSV-la save
                    pending = []
                    print(f"parsed {i + 1}/{len(todo)} | India jobs (indha run): {saved}")
                polite_sleep()
        finally:
            save_rows(pending)                                    # Ctrl+C pannaalum irukkurathu save aagum
            browser.close()

    return saved


def print_results():
    """CSV-la irukkura jobs-ai terminal-la summary-aa print pannum."""
    if not os.path.exists(OUTPUT_FILE):
        print("Job onnum kidaikala.")
        return
    print("\n" + "=" * 60)
    print("SAVED JOBS")
    print("=" * 60)
    with open(OUTPUT_FILE, encoding="utf-8-sig", newline="") as f:
        for i, r in enumerate(csv.DictReader(f), 1):
            print(f"{i}. {r['Job Name']}")
            print(f"   {r['Job Location']}  |  {r['Posted Day'] or '-'}  |  ID: {r['Job ID']}")
            print(f"   Skills: {r['Skills'][:80] or '-'}")
            print(f"   {r['Job Link']}\n")


def main():
    if not RESUME:
        if os.path.exists(OUTPUT_FILE):
            os.remove(OUTPUT_FILE)

    saved = scrape()

    if saved == 0 and not os.path.exists(OUTPUT_FILE):
        with open(OUTPUT_FILE, "w", newline="", encoding="utf-8-sig") as f:
            csv.DictWriter(f, fieldnames=FIELDS).writeheader()
        print("India jobs edhuvum kidaikala - job page-la Location / Posted label check pannunga.")
    print(f"\nMudinjuchu! Indha run-la {saved} jobs -> {OUTPUT_FILE}")
    print_results()


if __name__ == "__main__":
    main()