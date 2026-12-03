import requests, csv, time, os, re, html, random
from collections import Counter
from datetime import date, timedelta

# ---------------- SETTINGS ----------------
HOST = "https://genpact.wd108.myworkdayjobs.com"
TENANT, SITE = "genpact", "External_Careers"
LIST_URL = f"{HOST}/wday/cxs/{TENANT}/{SITE}/jobs"
OUTPUT_FILE = "genpact_jobs_details.csv"

LAST_N_DAYS = 7         # 7 = kadaisi 7 naal (indru-um serthu). 1 na indru + netru
PAGE_DELAY = 8          # seconds between requests (429 vandha 10 or 12 aakkunga)
EARLY_STOP = True       # List date-order-la (pudhusu modhal) varudhu, so pazhaya jobs vandha udane nirutthidum
INDIA_ONLY = True       # India jobs mattum venum na True, ellaa country venum na False
# Ovvoru role-ukkum thanithaniyaa Workday-la search pannum ([] na ellaa jobs)
SEARCH_TERMS = ["Data Engineer", "Data Analyst", "Business Analyst", "Analyst", "Software Engineer"]
# Job title-la idhula edhaavadhu irundha mattum edukkum ([] na title filter illa)
# Gavanam: "analyst" nu irundhaale Data Analyst, Business Analyst ellaam vandhidum.
# Data/Business analyst mattum venum na "analyst" ai neekkidunga.
TITLE_KEYWORDS = ["data engineer", "data analyst", "business analyst", "analyst", "software engineer"]
EARLY_STOP_PAGES = 2    # thodarndhu ethanai pages-la recent job illa na nirutthanum
FETCH_DETAILS = True    # False na description/qualifications/skills edukkaadhu (romba fast, 429 kammi)
RESUME = True           # True na munnaadi save aana jobs-ai thirumba edukkaadhu, CSV-ai delete pannaadhu
# ------------------------------------------

session = requests.Session()
delay = PAGE_DELAY      # 429 vandha idhu thaanaa athigam aagum

HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Origin": HOST,
    "Referer": f"{HOST}/{SITE}",
}

# CSV column-gal. Venam na intha list-la irundhu neekkidalaam (row-layum neekkanum)
FIELDS = ["job_name", "location", "posted_on", "posted_date", "job_link",
          "job_description", "qualifications", "required_skills"]


# ---------------- Network helpers ----------------
def polite_sleep():
    """Fixed delay + konjam random jitter (bot maathiri theriyaadhu)."""
    time.sleep(delay + random.uniform(0, 2))


def request_with_retry(method, url, retries=12, **kwargs):
    """429 and connection error vandha wait panni, thirumba try pannum."""
    global session, delay
    for attempt in range(retries):
        try:
            r = session.request(method, url, headers=HEADERS, timeout=30, **kwargs)
        except (requests.exceptions.ConnectionError,
                requests.exceptions.Timeout) as e:
            wait = 20 * (attempt + 1)
            print(f"  Connection error ({type(e).__name__}), {wait} sec wait pannitu thirumba try pannuren...")
            session.close()
            session = requests.Session()
            time.sleep(wait)
            continue

        if r.status_code == 429:
            delay = min(delay + 2, 20)   # adutha requests-ellaam konjam mellave pogum
            wait = int(r.headers.get("Retry-After", 60 * (attempt + 1)))
            print(f"  429 vandhuchu, {wait} sec wait pannuren (delay ippo {delay}s)...")
            time.sleep(wait)
            continue

        r.raise_for_status()
        return r
    raise RuntimeError("Romba time fail aayiduchu. 10 min kazhichu thirumba try pannunga.")


def fetch_page(offset, applied_facets=None, limit=20, search_text=""):
    payload = {
        "appliedFacets": applied_facets or {},
        "limit": limit,
        "offset": offset,
        "searchText": search_text,
    }
    return request_with_retry("POST", LIST_URL, json=payload).json()


def get_details(external_path):
    url = f"{HOST}/wday/cxs/{TENANT}/{SITE}{external_path}"
    return request_with_retry("GET", url).json().get("jobPostingInfo", {})


# ---------------- India filter ----------------
def find_india_facet():
    """Workday facets-la 'India' ulla ellaa values-aiyum (country allathu location) thedi,
    adhoda facet peyar + ID-ai kudukkum. Facet peyar enna irundhaalum velai seiyum."""
    data = fetch_page(0)          # normal page-oda same request (limit=20)
    found = {}                    # facetParameter -> [ids]
    names = []                    # debug-ukku ellaa facet peyargal

    def walk(node, parent=None):
        if isinstance(node, list):
            for v in node:
                walk(v, parent)
        elif isinstance(node, dict):
            fp = node.get("facetParameter") or parent
            if node.get("facetParameter") and node["facetParameter"] not in names:
                names.append(node["facetParameter"])
            # leaf value (id + descriptor) -> India-vaa nu paarkkum
            if node.get("id") and parent and "india" in str(node.get("descriptor", "")).lower():
                found.setdefault(parent, []).append(node["id"])
            if isinstance(node.get("values"), list):
                walk(node["values"], fp)

    walk(data.get("facets", []))

    if not found:
        print("  Facets kidaichadhu (debug):", names)
        return None

    # 'country' facet irundha adhai mudhal-la edukkum, illana modhal match
    key = next((k for k in found if "country" in k.lower()), next(iter(found)))
    print(f"  India facet: {key} ({len(found[key])} value)")
    return {key: found[key]}


def looks_indian(loc):
    """Facet kidaikkala na mattum use aagum fallback."""
    t = (loc or "").lower()
    return "india" in t or t.startswith("ind-") or "locations" in t  # "2 Locations" maathiri irundha vachukkum


# ---------------- Text helpers ----------------
def days_ago(posted_text):
    """'Posted Today' -> 0, 'Posted Yesterday' -> 1, 'Posted 5 Days Ago' -> 5,
    'Posted 30+ Days Ago' -> 30. Puriyala na None. (Filter-ukku mattum, CSV-la varaadhu)"""
    t = (posted_text or "").lower()
    if "today" in t:
        return 0
    if "yesterday" in t:
        return 1
    m = re.search(r"(\d+)", t)
    return int(m.group(1)) if m else None


def html_to_lines(html_text):
    """Job description HTML-ai clean text lines-aa maathum."""
    t = html_text or ""
    t = re.sub(r"(?i)<br\s*/?>", "\n", t)
    t = re.sub(r"(?i)</(p|div|h[1-6]|ul|ol|tr)>", "\n", t)
    t = re.sub(r"(?i)<li[^>]*>", "- ", t)
    t = re.sub(r"(?i)</li>", "\n", t)
    t = re.sub(r"<[^>]+>", "", t)
    t = html.unescape(t).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in t.split("\n")]
    return [ln for ln in lines if ln and ln != "-"]


QUAL_START = re.compile(
    r"^(qualifications we seek|minimum qualification|minimum requirement|qualifications\b)", re.I)
SKILLS_START = re.compile(r"^required skills", re.I)
SKILLS_END = re.compile(
    r"^(language\b|job type|additional job location|remote type|work shift|"
    r"master skill list|why join genpact|genpact is an equal|furthermore, please do note)", re.I)
QUAL_END = re.compile(r"^(why join genpact|genpact is an equal|furthermore, please do note)", re.I)

# Description-oda mudivu (qualifications illaadha jobs-ukkum footer varaama thadukkum)
FOOTER = re.compile(
    r"^(why join genpact|genpact is an equal|furthermore, please do note|job type|"
    r"additional job location|remote type|work shift|master skill list)", re.I)
# "Job Description" heading (same line-la text irundhaalum edukkum)
DESC_HEADING = re.compile(r"^(job description|role description)\b\s*:?\s*(.*)$", re.I)
RESP_START = re.compile(r"^(key responsibilities|responsibilities|roles? (and|&) responsibilities)", re.I)
# Genpact-oda common intro lines (description-la vara koodaadhu)
INTRO = re.compile(
    r"^(ready to turn bold ideas|at genpact, we|if you thrive in a fast-moving|"
    r"genpact \(nyse|get to know us)", re.I)


def split_sections(html_text):
    """Description, qualifications, required skills-ai pirikkum."""
    lines = html_to_lines(html_text)

    qual_i = next((i for i, ln in enumerate(lines) if QUAL_START.match(ln)), None)
    skills_i = next((i for i, ln in enumerate(lines) if SKILLS_START.match(ln)), None)
    footer_i = next((i for i, ln in enumerate(lines) if FOOTER.match(ln)), None)

    # Description mudiyura idam = qualifications / required skills / footer-la edhu modhal-la varudho
    ends = [x for x in (qual_i, skills_i, footer_i) if x is not None]
    desc_end = min(ends) if ends else len(lines)
    head = lines[:desc_end]

    # Description aarambikkura idam
    description = []
    for i, ln in enumerate(head):
        m = DESC_HEADING.match(ln)
        if m:
            first = m.group(2).strip()          # heading-oda same line-la text irundha
            description = ([first] if first else []) + head[i + 1:]
            break

    if not description:
        # "Job Description" heading illa -> "Responsibilities" heading-la irundhu
        i = next((i for i, ln in enumerate(head) if RESP_START.match(ln)), None)
        if i is not None:
            description = head[i:]

    if not description:
        # Rendume illa -> Genpact intro lines-ku pinnaadi irundhu
        last_intro = max((i for i, ln in enumerate(head[:20]) if INTRO.match(ln)), default=None)
        description = head[last_intro + 1:] if last_intro is not None else head

    # Qualifications = qualifications heading-la irundhu Required Skills / Why join varaikkum
    qualifications = []
    if qual_i is not None:
        q_end = len(lines)
        for j in range(qual_i + 1, len(lines)):
            if SKILLS_START.match(lines[j]) or QUAL_END.match(lines[j]):
                q_end = j
                break
        qualifications = lines[qual_i:q_end]

    # Required Skills = heading-ku keezhe, Language/Job Type varaikkum
    skills = []
    if skills_i is not None:
        s_end = len(lines)
        for j in range(skills_i + 1, len(lines)):
            if SKILLS_END.match(lines[j]):
                s_end = j
                break
        skills = lines[skills_i + 1:s_end]

    def clip(items):
        return "\n".join(items)[:32000]  # Excel cell limit

    return clip(description), clip(qualifications), clip(skills)


# ---------------- Saving ----------------
def save_rows(rows):
    if not rows:
        return
    for attempt in range(10):
        try:
            file_exists = os.path.exists(OUTPUT_FILE)
            with open(OUTPUT_FILE, "a", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
                if not file_exists:
                    writer.writeheader()
                writer.writerows(rows)
            return
        except PermissionError:
            print(f"  '{OUTPUT_FILE}' vera app-la (Excel/WPS/VS Code) open-la irukku. "
                  f"Close pannunga, 15 sec-la thirumba try pannuren...")
            time.sleep(15)
    raise RuntimeError(f"{OUTPUT_FILE}-ai save panna mudiyala. File-ai close panni thirumba run pannunga.")


# ---------------- Scraping ----------------
def scrape_term(term, india, seen, rows):
    """Oru search word-ukku (e.g. 'Data Engineer') pages-ai paathu rows-la serkkum."""
    print(f"\n=== Search: '{term or 'ellaa jobs'}' ===")
    offset, total, empty_pages = 0, None, 0

    while True:
        data = fetch_page(offset, india, search_text=term)
        if total is None:
            total = data.get("total", 0)
        postings = data.get("jobPostings", [])
        if not postings:
            print(f"  offset {offset}-la Workday jobs anuppala, nirutthuren.")
            break
        # debug: indha page-la 'postedOn' ethanai yenna irukku nu kaattum
        print("  postedOn:", dict(Counter(p.get("postedOn") for p in postings)))

        recent_on_page = 0
        page_start = len(rows)
        for p in postings:
            d = days_ago(p.get("postedOn"))
            if d is None or d > LAST_N_DAYS:
                continue  # last N days illa, skip
            recent_on_page += 1

            # Title-la keyword irukkaa nu paarkkum
            title = (p.get("title") or "").lower()
            if TITLE_KEYWORDS and not any(k.lower() in title for k in TITLE_KEYWORDS):
                continue

            # Facet kidaikkala na, location text-la India check pannum
            if INDIA_ONLY and not india and not looks_indian(p.get("locationsText")):
                continue

            path = p.get("externalPath")
            if path in seen:
                continue  # munnaadi vera search-la / munnaadi run-la already save aachu
            seen.add(path)

            row = {
                "job_name": p.get("title"),
                "location": p.get("locationsText"),
                "posted_date": (date.today() - timedelta(days=d)).isoformat(),   # unmaiyaana date
                "job_link": f"{HOST}/en-US/{SITE}{path}",
                "job_description": "",
                "qualifications": "",
                "required_skills": "",
            }

            # Ovvoru job-oda details page (description, qualifications, skills)
            if FETCH_DETAILS:
                try:
                    det = get_details(path)
                    desc, qual, skills = split_sections(det.get("jobDescription", ""))
                    row["job_description"] = desc
                    row["qualifications"] = qual
                    row["required_skills"] = skills
                except Exception as e:
                    print("  details error:", p.get("title"), "->", e)
                polite_sleep()
            rows.append(row)

        save_rows(rows[page_start:])  # ovvoru page mudinjathum CSV-la save aagum
        offset += 20
        print(f"  {min(offset, total)}/{total} paathachu, {len(rows)} jobs ippodhaikku kidaichadhu")

        # thodarndhu EARLY_STOP_PAGES pages-la recent job illa na, pinnaadi ellaam pazhaya jobs
        if EARLY_STOP:
            empty_pages = empty_pages + 1 if recent_on_page == 0 else 0
            if empty_pages >= EARLY_STOP_PAGES:
                print("  recent job illa, EARLY_STOP-ala indha search-ai nirutthuren.")
                break
        if offset >= total:
            break
        polite_sleep()


def scrape():
    seen = set()

    # Resume: munnaadi CSV-la save aana jobs-ai skip pannum
    if RESUME and os.path.exists(OUTPUT_FILE):
        with open(OUTPUT_FILE, encoding="utf-8-sig", newline="") as f:
            for r in csv.reader(f):
                for cell in r:
                    if cell.startswith(HOST) and "/job/" in cell:
                        seen.add(cell[cell.index("/job/"):])
                        break
        print(f"  Resume: {len(seen)} jobs already saved, avai skip pannuren.")

    # India filter
    india = None
    if INDIA_ONLY:
        india = find_india_facet()
        if india:
            print("India filter set aayiduchu:", india)
        else:
            print("India facet kidaikkala, location text vachu filter pannuren.")
        polite_sleep()

    rows = []
    terms = SEARCH_TERMS or [""]
    for k, term in enumerate(terms):
        scrape_term(term, india, seen, rows)
        if k < len(terms) - 1:
            polite_sleep()

    return rows


def print_results():
    """CSV-la irukkura jobs-ai terminal-la summary-aa print pannum."""
    if not os.path.exists(OUTPUT_FILE):
        print("Last", LAST_N_DAYS, "days-la job onnum kidaikala.")
        return
    print("\n" + "=" * 60)
    print(f"LAST {LAST_N_DAYS} DAYS JOBS")
    print("=" * 60)
    i = 0
    with open(OUTPUT_FILE, encoding="utf-8-sig", newline="") as f:
        for row in csv.reader(f):
            if len(row) < 8 or not row[4].startswith(HOST):
                continue  # header allathu kaali row
            i += 1
            print(f"{i}. {row[0]}")
            print(f"   {row[1]}  |  {row[2]} ({row[3]})")
            print(f"   Skills: {row[7][:80] or '-'}")
            print(f"   {row[4]}\n")


def main():
    if not RESUME and os.path.exists(OUTPUT_FILE):
        os.remove(OUTPUT_FILE)

    rows = scrape()

    print(f"\nMudinjuchu! Last {LAST_N_DAYS} days-la {len(rows)} jobs -> {OUTPUT_FILE}")
    print_results()


if __name__ == "__main__":
    main()