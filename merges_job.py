"""
Combined India job scraper  ->  Genpact + EY + Deloitte + Zensar + Sonata
===========================================================================
Same style as your Capgemini / PwC / Hexaware / TechM / Birlasoft script:
one standalone file, one common set of columns, one merged output.
No other company .py file is needed.

Output files (created next to this script):
    merge_job.csv           <- all companies in one CSV
    jobs.db                 <- SQLite database, table "jobs"

Common columns:
    source, keyword, job_id, title, location, min_experience, max_experience,
    skills, posted_date, job_link, description, qualification

Setup (run once):
    pip install playwright beautifulsoup4 pandas requests python-dateutil
    playwright install chromium

Run (it asks you 3 questions: company, job role, how many days):
    python job_scraper_2.py
        Company (Genpact / EY / Deloitte / Zensar / Sonata / all): genpact
        Job role / keyword: data engineer
        How many days back? (7 = last 7 days, Enter = all jobs): 7

Or skip the questions:
    python job_scraper_2.py -c genpact -k "data engineer" -d 7        # last 7 days
    python job_scraper_2.py -c ey -k "data engineer" -d 0             # all days, no date limit
    python job_scraper_2.py -c deloitte -k "python, java"             # several keywords
    python job_scraper_2.py -c all -k "data analyst" -d 7 --limit 5   # quick test, 5 jobs per site
Only the company you choose is scraped ("all" runs all five).

Every matching job is saved to BOTH:
    * CSV  -> merge_job.csv
    * SQL  -> jobs.db (SQLite), table "jobs"

Re-running is safe: jobs already saved are skipped (resume support).

How the file is organised
    1. CONFIG          - everything you may want to change
    2. HELPERS         - small shared functions (cleaning, dates, experience, browser)
    3. Store           - reads / appends / dedupes merge_job.csv
    4. Scraper classes - one class per website (each one only has to implement run())
    5. Database + main - runs the chosen scrapers and saves to SQL
"""

import argparse
import asyncio
import difflib
import html
import os
import random
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from urllib.parse import urljoin, urlencode

import pandas as pd
import requests
from bs4 import BeautifulSoup
from dateutil import parser as dateparser
from playwright.async_api import async_playwright
from playwright.sync_api import sync_playwright

# your settings (job role, days, India only) are in config.py, next to this file
from config import DAYS as DEFAULT_DAYS, INDIA_ONLY, JOB_ROLE

# =============================== 1. CONFIG ===============================
# ---- search / filters (the keyword itself is typed when you run the program) ----
KEYWORDS = []                    # filled at runtime from your input - do not edit here
MATCH_DESCRIPTION = True         # also look for the keyword inside the job description
KEEP_IF_NO_DATE = True           # keep jobs whose posted date is unknown

# ---- browser / politeness ----
HEADLESS = True                  # False = watch the browser (useful for debugging)
MIN_DELAY, MAX_DELAY = 1.5, 3.5  # random pause between requests (seconds)
RETRIES = 3
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# ---- output ----
MERGED_CSV = "merge_job.csv"
OLD_CSVS = ["genpact_jobs.csv", "ey_jobs.csv", "deloitte_jobs.csv",
            "zensar_jobs.csv", "sonata_jobs.csv"]   # old files: read only, never written
DB_PATH = "jobs.db"              # SQLite database file (created automatically)
DB_TABLE = "jobs"
COLUMNS = ["source", "keyword", "job_id", "title", "location", "min_experience", "max_experience",
           "skills", "posted_date", "job_link", "description", "qualification"]
CELL_LIMIT = 32000               # Excel cell limit

# ---- per-site settings ----
GENPACT = {
    "host": "https://genpact.wd108.myworkdayjobs.com",
    "tenant": "genpact",
    "site": "External_Careers",
    "page_delay": 8,             # seconds between requests (raise to 10-12 if you get 429)
    "early_stop": True,          # list is newest-first, so stop when old jobs start
    "early_stop_pages": 2,       # pages in a row without a recent job -> stop
    "fetch_details": True,       # False = no description/skills (very fast, fewer 429)
}
EY = {
    "board_url": "https://eyglobal.yello.co/job_boards/c1riT--B2O-KySgYWsZO1Q?locale=en",
    "page_delay": 2,
}
DELOITTE = {
    "list_url": "https://southasiacareers.deloitte.com/go/Deloitte-India/718244/",
    "page_size": 25,             # the site shows 25 jobs per list page
    "page_delay": 2,             # raise to 4-5 if the site blocks you
}
ZENSAR = {
    "list_url": ("https://fa-etvl-saasfaprod1.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/jobs"
                 "?lastSelectedFacet=LOCATIONS&selectedLocationsFacet="
                 "300000000435151%3B300000000389881%3B300000000435178%3B300000000435310%3B300000000435430"),
    "max_load_more": 60,
    "concurrency": 3,            # parallel detail pages
    "page_timeout_ms": 60000,
    # True  = open only jobs whose TITLE has the keyword (fast)
    # False = open every job and also search the description (slow but finds more)
    "open_only_title_matches": True,
}
SONATA = {
    "list_url": "https://www.sonata-software.com/careers/explore",
    "max_load_more": 40,
    "concurrency": 3,
    "page_timeout_ms": 60000,
    "open_only_title_matches": True,
}
CARD_DESC_MAX_CHARS = 3000       # Zensar / Sonata: description max length
CARD_SKILLS_MAX_CHARS = 500      # Zensar / Sonata: skills max length
# ========================================================================


# =============================== 2. HELPERS =============================
class LimitReached(Exception):
    """Raised by emit() when --limit new jobs have been collected."""


def pause(delay=None):
    if delay is None:
        time.sleep(random.uniform(MIN_DELAY, MAX_DELAY))
    else:
        time.sleep(delay + random.uniform(0, 1.5))   # fixed delay + a little jitter


def clean(s):
    return re.sub(r"\s+", " ", s or "").strip()


def shorten(s, n):
    """Cut at a word boundary and add '...' when longer than n characters."""
    s = clean(s)
    if len(s) <= n:
        return s
    return s[:n].rsplit(" ", 1)[0].rstrip(" ,;:-") + "..."


def clean_text(raw):
    """Escaped/raw HTML -> one clean line of plain text."""
    text = raw or ""
    for _ in range(3):                        # unescape until stable (&amp;lt; etc.)
        unescaped = html.unescape(text)
        if unescaped == text:
            break
        text = unescaped
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|li|ul|ol|h[1-6]|tr)>", "\n", text)
    text = re.sub(r"(?i)<li[^>]*>", "• ", text)
    text = BeautifulSoup(text, "html.parser").get_text()
    text = text.replace("\xa0", " ").replace("Â", " ")
    return " ".join(text.split())             # collapse everything into one paragraph


def parse_experience(text):
    """'3-5 years' / '5+ years' / '2 to 4 yrs'  ->  (min, max) as strings."""
    text = text or ""
    m = (re.search(r"years? of experience[^0-9]{0,40}(\d+)\s*(?:\+|(?:-|–|to)\s*(\d+))?", text, re.I)
         or re.search(r"(\d+)\s*(?:\+|(?:-|–|to)\s*(\d+))?\s*(?:years|yrs)", text, re.I))
    if not m:
        return "", ""
    return m.group(1), m.group(2) or ""


def is_recent(posted, days_back):
    """True if posted (YYYY-MM-DD) is within the last days_back days."""
    if not days_back:
        return True
    try:
        d = datetime.strptime(str(posted)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return KEEP_IF_NO_DATE
    return d >= date.today() - timedelta(days=days_back)


def iso(d):
    """datetime/date -> 'YYYY-MM-DD' ('' if None)."""
    return d.strftime("%Y-%m-%d") if d else ""


INDIA_WORDS = [
    "india", "bengaluru", "bangalore", "hyderabad", "chennai", "mumbai", "pune",
    "kolkata", "delhi", "gurgaon", "gurugram", "noida", "kochi", "cochin",
    "trivandrum", "thiruvananthapuram", "ahmedabad", "coimbatore", "jaipur",
    "chandigarh", "mysore", "mysuru", "nagpur", "indore", "bhubaneswar",
    "vadodara", "lucknow", "kanchipuram", "thane", "navi mumbai", "visakhapatnam",
]
INDIA_RE = re.compile(r"\b(" + "|".join(INDIA_WORDS) + r")\b", re.I)


def looks_india(text):
    """True if the location text looks Indian ('Delhi, IN', 'IND-Bengaluru', 'Pune ...')."""
    t = text or ""
    if re.search(r",\s*IN\b", t) or re.match(r"\s*IND\s*-", t, re.I):
        return True
    return bool(INDIA_RE.search(t))


VOCAB = set()      # every word seen in job titles/skills (used for "did you mean")


def tokens(text):
    """'Senior Data Engineer - C++ / .NET' -> ['senior','data','engineer','c++','net']"""
    return [t.strip(".") for t in re.findall(r"[a-z0-9+#.]+", (text or "").lower()) if t.strip(".")]


def stem(word):
    """Very small stemmer so engineer / engineers / engineering all match each other."""
    w = word.lower()
    changed = True
    while changed and len(w) > 4:
        changed = False
        for suf in ("ing", "ers", "ed", "er", "es", "s"):
            if w.endswith(suf) and len(w) - len(suf) >= 4:
                w = w[:-len(suf)]
                changed = True
                break
    return w


def has_sequence(seq, sub):
    """True if the words in sub appear next to each other, in order, inside seq."""
    n = len(sub)
    return n > 0 and any(seq[i:i + n] == sub for i in range(len(seq) - n + 1))


def find_keyword(title="", skills="", description=""):
    """
    Return the first typed keyword found in the job text, or None if nothing matches.
    Whole words, any word ending ('engineer' also finds 'Engineers' / 'Engineering').
    No keywords typed at all -> everything matches (returns "").
    """
    if not KEYWORDS:
        return ""
    VOCAB.update(t for t in tokens(title + " " + skills) if len(t) >= 4)
    parts = [[stem(t) for t in tokens(x)] for x in (title, skills, description) if x]
    for kw in KEYWORDS:
        want = [stem(t) for t in tokens(kw)]
        if any(has_sequence(part, want) for part in parts):
            return kw
    return None


def suggest_keywords():
    """Correct typos in KEYWORDS using words seen in real job titles. Returns the new list."""
    vocab = sorted(VOCAB)
    known = {stem(v) for v in vocab}
    fixed_list = []
    for kw in KEYWORDS:
        fixed = []
        for w in kw.split():
            if w.lower() in VOCAB or stem(w) in known:
                fixed.append(w)
            else:
                close = difflib.get_close_matches(w.lower(), vocab, n=1, cutoff=0.75)
                fixed.append(close[0] if close else w)
        fixed_list.append(" ".join(fixed))
    return fixed_list


def make_row(source, job_id="", title="", location="", experience_text="", skills="",
             posted_date="", job_link="", description="", qualification=""):
    """Build one row in the common format. Min/Max experience are worked out here."""
    exp_min, exp_max = parse_experience(experience_text)
    if not exp_min:
        exp_min, exp_max = parse_experience(description)
    return {
        "source": source,
        "keyword": "",                 # filled in by Scraper.accept()
        "job_id": str(job_id or ""),
        "title": (title or "").strip(),
        "location": location or "",
        "min_experience": exp_min,
        "max_experience": exp_max,
        "skills": (skills or "")[:CELL_LIMIT],
        "posted_date": str(posted_date or "")[:10],
        "job_link": job_link or "",
        "description": (description or "")[:CELL_LIMIT],
        "qualification": (qualification or "")[:CELL_LIMIT],
    }


@contextmanager
def browser_page(headless=HEADLESS, timeout=None):
    """Open Chromium, give back (context, page), always close it afterwards."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        ctx = browser.new_context(user_agent=USER_AGENT, locale="en-US",
                                  viewport={"width": 1400, "height": 900})
        if timeout:
            ctx.set_default_timeout(timeout)
        page = ctx.new_page()
        try:
            yield ctx, page
        finally:
            browser.close()


def norm(s):
    """Heading compare: small letters, punctuation removed (commas, apostrophes ...)."""
    return re.sub(r"\s+", " ", re.sub(r"[^a-z ]", " ", (s or "").lower())).strip()


# ================================ 3. STORE ===============================
def dedupe(df, key):
    """Drop duplicate jobs (newest wins). Rows with a blank key are kept, never merged."""
    blank = df[key].astype(str).str.strip() == ""
    return pd.concat([df[blank], df[~blank].drop_duplicates(subset=key, keep="last")])


class Store:
    """All companies share merge_job.csv. Rows are appended as scraped, so a crash loses nothing."""

    def __init__(self, scraper):
        self.scraper = scraper
        self.path = MERGED_CSV

    def _read(self):
        """This company's rows from merge_job.csv."""
        df = pd.DataFrame(saved_rows(self.path), columns=COLUMNS)
        return df[df["source"] == self.scraper.name]

    def _write(self, df):
        old = pd.DataFrame(saved_rows(self.path), columns=COLUMNS)
        df = pd.concat([old[old["source"] != self.scraper.name], df])[COLUMNS]  # keep other companies
        write_csv(df, self.path)

    def prepare(self):
        """Load old file, drop duplicates."""
        df = dedupe(self._read(), self.scraper.key)
        self._write(df)
        return df

    def done_keys(self):
        """Keys of jobs that are fully saved. Incomplete rows are scraped again."""
        df = self._read()
        return {r[self.scraper.key] for r in df.to_dict("records")
                if r[self.scraper.key] and self.scraper.is_complete(r)}

    def append(self, row):
        pd.DataFrame([row], columns=COLUMNS).to_csv(
            self.path, mode="a", index=False,
            header=not os.path.exists(self.path), encoding="utf-8-sig")

    def finalize(self):
        """Newest row wins if a job was scraped twice (e.g. a re-scrape)."""
        df = dedupe(self._read(), self.scraper.key)
        self._write(df)
        return df


# ========================== 4. SCRAPER CLASSES ===========================
class Scraper:
    """Base class. A scraper only has to implement run(done, emit, keyword)."""
    name = ""             # used for the source column and the CSV file name
    key = "job_link"      # column that uniquely identifies a job (for resume / dedupe)
    days_back = None      # date filter (None = off); set from your answer in run_one()
    headless = HEADLESS
    server_search = True  # True = the site can search by keyword itself (run once per keyword)

    def run(self, done, emit, keyword=None):
        raise NotImplementedError

    def bump(self, reason):
        """Count a skipped job (printed as one summary line, not one line per job)."""
        stats = self.__dict__.setdefault("stats", {})
        stats[reason] = stats.get(reason, 0) + 1

    def is_complete(self, row):
        """Is this saved row good enough to skip next time?"""
        return bool(row.get("description"))

    def accept(self, row):
        """Keyword + date filters, same for every site. Also records which keyword matched."""
        hit = find_keyword(row["title"], row["skills"],
                           row["description"] if MATCH_DESCRIPTION else "")
        if hit is None:
            self.bump("no keyword match")
            return False
        row["keyword"] = hit
        if not is_recent(row["posted_date"], self.days_back):
            self.bump(f"older than {self.days_back} days")
            return False
        return True


# ------------------------------- Genpact --------------------------------
GP_QUAL_START = re.compile(
    r"^(qualifications we seek|minimum qualification|minimum requirement|qualifications\b)", re.I)
GP_SKILLS_START = re.compile(r"^required skills", re.I)
GP_SKILLS_END = re.compile(
    r"^(language\b|job type|additional job location|remote type|work shift|"
    r"master skill list|why join genpact|genpact is an equal|furthermore, please do note)", re.I)
GP_QUAL_END = re.compile(r"^(why join genpact|genpact is an equal|furthermore, please do note)", re.I)
GP_FOOTER = re.compile(
    r"^(why join genpact|genpact is an equal|furthermore, please do note|job type|"
    r"additional job location|remote type|work shift|master skill list)", re.I)
GP_DESC_HEADING = re.compile(r"^(job description|role description)\b\s*:?\s*(.*)$", re.I)
GP_RESP_START = re.compile(r"^(key responsibilities|responsibilities|roles? (and|&) responsibilities)", re.I)
GP_INTRO = re.compile(
    r"^(ready to turn bold ideas|at genpact, we|if you thrive in a fast-moving|"
    r"genpact \(nyse|get to know us)", re.I)


def gp_html_to_lines(html_text):
    """Job description HTML -> clean text lines."""
    t = html_text or ""
    t = re.sub(r"(?i)<br\s*/?>", "\n", t)
    t = re.sub(r"(?i)</(p|div|h[1-6]|ul|ol|tr)>", "\n", t)
    t = re.sub(r"(?i)<li[^>]*>", "- ", t)
    t = re.sub(r"(?i)</li>", "\n", t)
    t = re.sub(r"<[^>]+>", "", t)
    t = html.unescape(t).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in t.split("\n")]
    return [ln for ln in lines if ln and ln != "-"]


def gp_split_sections(html_text):
    """Description, qualifications, required skills (as three strings)."""
    lines = gp_html_to_lines(html_text)

    qual_i = next((i for i, ln in enumerate(lines) if GP_QUAL_START.match(ln)), None)
    skills_i = next((i for i, ln in enumerate(lines) if GP_SKILLS_START.match(ln)), None)
    footer_i = next((i for i, ln in enumerate(lines) if GP_FOOTER.match(ln)), None)

    ends = [x for x in (qual_i, skills_i, footer_i) if x is not None]
    desc_end = min(ends) if ends else len(lines)
    head = lines[:desc_end]

    description = []
    for i, ln in enumerate(head):
        m = GP_DESC_HEADING.match(ln)
        if m:
            first = m.group(2).strip()
            description = ([first] if first else []) + head[i + 1:]
            break
    if not description:
        i = next((i for i, ln in enumerate(head) if GP_RESP_START.match(ln)), None)
        if i is not None:
            description = head[i:]
    if not description:
        last_intro = max((i for i, ln in enumerate(head[:20]) if GP_INTRO.match(ln)), default=None)
        description = head[last_intro + 1:] if last_intro is not None else head

    qualifications = []
    if qual_i is not None:
        q_end = len(lines)
        for j in range(qual_i + 1, len(lines)):
            if GP_SKILLS_START.match(lines[j]) or GP_QUAL_END.match(lines[j]):
                q_end = j
                break
        qualifications = lines[qual_i:q_end]

    skills = []
    if skills_i is not None:
        s_end = len(lines)
        for j in range(skills_i + 1, len(lines)):
            if GP_SKILLS_END.match(lines[j]):
                s_end = j
                break
        skills = lines[skills_i + 1:s_end]

    def tidy(items):
        return [re.sub(r"^-\s*", "", x) for x in items]

    return " ".join(tidy(description)), " ".join(tidy(qualifications)), "; ".join(tidy(skills))


def gp_days_ago(posted_text):
    """'Posted Today' -> 0, 'Posted Yesterday' -> 1, 'Posted 5 Days Ago' -> 5,
    'Posted 30+ Days Ago' -> 30. Unknown -> None."""
    t = (posted_text or "").lower()
    if "today" in t:
        return 0
    if "yesterday" in t:
        return 1
    m = re.search(r"(\d+)", t)
    return int(m.group(1)) if m else None


class GenpactScraper(Scraper):
    """
    Workday JSON API (plain requests, no browser).
      1. POST the list endpoint (newest first, keyword = Workday's own search)
      2. GET each job's details for description / qualifications / required skills
    """
    name = "genpact"
    key = "job_link"

    def __init__(self, cfg=GENPACT):
        self.cfg = cfg
        self.host = cfg["host"]
        self.list_url = f"{self.host}/wday/cxs/{cfg['tenant']}/{cfg['site']}/jobs"
        self.session = requests.Session()
        self.delay = cfg["page_delay"]
        self.checked = set()          # jobs already opened in this run (several keywords)
        self.headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "Origin": self.host,
            "Referer": f"{self.host}/{cfg['site']}",
        }

    def sleep(self):
        time.sleep(self.delay + random.uniform(0, 2))

    def request(self, method, url, retries=12, **kwargs):
        """429 and connection errors: wait, then try again."""
        for attempt in range(retries):
            try:
                r = self.session.request(method, url, headers=self.headers, timeout=30, **kwargs)
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                wait = 20 * (attempt + 1)
                print(f"  Connection error ({type(e).__name__}), waiting {wait}s then retrying...")
                self.session.close()
                self.session = requests.Session()
                time.sleep(wait)
                continue
            if r.status_code == 429:
                self.delay = min(self.delay + 2, 20)     # go slower from now on
                wait = int(r.headers.get("Retry-After", 60 * (attempt + 1)))
                print(f"  429 received, waiting {wait}s (delay is now {self.delay}s)...")
                time.sleep(wait)
                continue
            r.raise_for_status()
            return r
        raise RuntimeError("Failed too many times. Try again after 10 minutes.")

    def fetch_page(self, offset, facets=None, search_text="", limit=20):
        payload = {"appliedFacets": facets or {}, "limit": limit,
                   "offset": offset, "searchText": search_text}
        return self.request("POST", self.list_url, json=payload).json()

    def get_details(self, path):
        url = f"{self.host}/wday/cxs/{self.cfg['tenant']}/{self.cfg['site']}{path}"
        return self.request("GET", url).json().get("jobPostingInfo", {})

    def find_india_facet(self):
        """Find the 'India' value(s) in Workday facets -> {facetName: [ids]} (or None)."""
        data = self.fetch_page(0)
        found, names = {}, []

        def walk(node, parent=None):
            if isinstance(node, list):
                for v in node:
                    walk(v, parent)
            elif isinstance(node, dict):
                fp = node.get("facetParameter") or parent
                if node.get("facetParameter") and node["facetParameter"] not in names:
                    names.append(node["facetParameter"])
                if node.get("id") and parent and "india" in str(node.get("descriptor", "")).lower():
                    found.setdefault(parent, []).append(node["id"])
                if isinstance(node.get("values"), list):
                    walk(node["values"], fp)

        walk(data.get("facets", []))
        if not found:
            print("  India facet not found. Facets seen:", names)
            return None
        key = next((k for k in found if "country" in k.lower()), next(iter(found)))
        print(f"  India facet: {key} ({len(found[key])} value)")
        return {key: found[key]}

    @staticmethod
    def looks_indian(loc):
        """Fallback when no India facet: '2 Locations' is kept because we cannot tell."""
        t = (loc or "").lower()
        return "india" in t or t.startswith("ind-") or "locations" in t

    def run(self, done, emit, keyword=None):
        cfg = self.cfg
        india = None
        if INDIA_ONLY:
            india = self.find_india_facet()
            if not india:
                print("  Using the location text to filter India instead.")
            self.sleep()

        term = keyword or ""
        print(f"  Genpact search: '{term or 'all jobs'}'")
        offset, total, empty_pages = 0, None, 0
        while True:
            data = self.fetch_page(offset, india, term)
            if total is None:
                total = data.get("total", 0)
            postings = data.get("jobPostings", [])
            if not postings:
                print(f"  No jobs returned at offset {offset}, stopping.")
                break

            recent_on_page = 0
            for p in postings:
                d = gp_days_ago(p.get("postedOn"))
                if self.days_back and (d is None or d > self.days_back):
                    continue
                recent_on_page += 1

                if INDIA_ONLY and not india and not self.looks_indian(p.get("locationsText")):
                    self.bump("not India")
                    continue

                path = p.get("externalPath") or ""
                link = f"{self.host}/en-US/{cfg['site']}{path}"
                if link in done or link in self.checked:
                    continue
                self.checked.add(link)

                bullets = p.get("bulletFields") or []
                job_id = bullets[0] if bullets else ""
                desc = qual = skills = ""
                if cfg["fetch_details"]:
                    try:
                        det = self.get_details(path)
                        desc, qual, skills = gp_split_sections(det.get("jobDescription", ""))
                        job_id = det.get("jobReqId") or job_id
                    except Exception as e:
                        print(f"  details error: {p.get('title')} -> {e}")
                    self.sleep()
                if not job_id:
                    m = re.search(r"_([A-Za-z]*\d+)(?:-\d+)?$", path)
                    job_id = m.group(1) if m else path.rsplit("/", 1)[-1]

                posted = iso(date.today() - timedelta(days=d)) if d is not None else ""
                row = make_row(self.name, job_id=job_id, title=p.get("title"),
                               location=p.get("locationsText"), experience_text=qual,
                               skills=skills, posted_date=posted, job_link=link,
                               description=desc, qualification=qual)
                if self.accept(row):
                    emit(row)
                    print(f"  {row['job_id']} - {row['title']} | {row['location']} | {row['posted_date']}")

            offset += 20
            print(f"  {min(offset, total)}/{total} checked")
            if self.days_back and cfg["early_stop"]:
                empty_pages = empty_pages + 1 if recent_on_page == 0 else 0
                if empty_pages >= cfg["early_stop_pages"]:
                    print("  No recent jobs any more, stopping this search.")
                    break
            if offset >= total:
                break
            self.sleep()


# --------------------------------- EY -----------------------------------
EY_MONTHS = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"
# Link's row text (it holds the listed date, e.g. "May 14")
EY_ROW_JS = r"""el => { let n = el;
  for (let i = 0; i < 6 && n; i++) {
    const t = n.innerText || "";
    if (t.length < 600 && /\b(%s)[a-z]*\.? +\d{1,2}\b/.test(t)) return t;
    n = n.parentElement;
  }
  return ""; }""" % EY_MONTHS
EY_HEADINGS = [
    "job description", "description", "the opportunity", "your key responsibilities",
    "responsibilities", "key responsibilities", "requirements", "qualifications",
    "qualification", "skills and attributes", "skills and attributes for success",
    "skills", "required skills", "what we look for", "to qualify for the role you must have",
    "ideally, you will also have", "education", "experience", "what we offer",
    "about ey", "what working at ey offers", "apply", "location", "job id", "posted",
    "ideally, you'll also have", "ey | building a better working world",
]
EY_HEADINGS_N = {norm(h) for h in EY_HEADINGS}
EY_DESC_START_RE = re.compile(r"^(responsibilities\b|your career in\b)", re.I)
EY_DESC_STOP_N = {norm(h) for h in [
    "skills and attributes for success", "skills and attributes", "skills", "required skills",
    "to qualify for the role you must have", "qualifications", "qualification", "education",
    "what we look for", "ideally, you'll also have", "what we offer",
    "what working at ey offers", "about ey", "ey | building a better working world", "apply",
]}
EY_JOBID_RE = re.compile(r"^\d{5,9}$")


class EYScraper(Scraper):
    """
    EY Yello job board (browser).
      1. open the board, tick Country = India, scroll / click until every link is loaded
      2. open each job page for ID, location, skills, qualification, description
    The board has no keyword search, so every job in the date range is opened and filtered here.
    """
    name = "ey"
    key = "job_link"
    server_search = False

    def __init__(self, cfg=EY):
        self.cfg = cfg

    # ---- helpers ----
    @staticmethod
    def clean_location(loc):
        """'IND-Bengaluru' -> 'Bengaluru'"""
        return re.sub(r"^\s*IND\s*-\s*", "", loc or "", flags=re.I).strip()

    @staticmethod
    def after_label(lines, labels):
        """'Label: value' (same line) or the line after 'Label'."""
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

    @staticmethod
    def section(lines, start_names):
        """Lines from a heading up to the next heading."""
        starts = {norm(n) for n in start_names}
        out, capturing = [], False
        for line in lines:
            low = norm(line)
            if not capturing:
                if low in starts:
                    capturing = True
                continue
            if low in EY_HEADINGS_N and low not in starts:
                break
            out.append(line.strip())
        return clean(" ".join(out))

    @staticmethod
    def description(lines):
        """From 'Responsibilities:' / 'Your career in ...' up to Skills / Qualification."""
        start = next((i for i, l in enumerate(lines) if EY_DESC_START_RE.match(l)), None)
        if start is None:
            return ""
        out = []
        for line in lines[start:]:
            if out and norm(line) in EY_DESC_STOP_N:
                break
            out.append(line.strip())
        return clean(" ".join(out))

    @staticmethod
    def parse_posted(text):
        t = (text or "").lower()
        if "today" in t or "just now" in t:
            return datetime.now()
        if "yesterday" in t:
            return datetime.now() - timedelta(days=1)
        m = re.search(r"(\d+)\s*(hour|day|week|month)s?\s*ago", t)
        if m:
            n, unit = int(m.group(1)), m.group(2)
            return datetime.now() - timedelta(days={"hour": 0, "day": n, "week": n * 7, "month": n * 30}[unit])
        try:
            return dateparser.parse(text, dayfirst=False)
        except Exception:
            return None

    @staticmethod
    def parse_listed_date(text):
        """Board list shows 'May 14' (no year) -> datetime of this (or last) year."""
        m = re.search(rf"\b({EY_MONTHS})[a-z]*\.?\s+(\d{{1,2}})\b", text or "", re.I)
        if not m:
            return None
        try:
            now = datetime.now()
            d = datetime.strptime(f"{m.group(1).title()} {int(m.group(2))} {now.year}", "%b %d %Y")
            if d > now + timedelta(days=1):          # future date -> last year
                d = d.replace(year=now.year - 1)
            return d
        except ValueError:
            return None

    # ---- step 1: links ----
    @staticmethod
    def apply_india_filter(page):
        """Board: Country/Region -> India. A failure does not stop the script."""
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
            print("  India filter set on the board.")
        except Exception as e:
            print(f"  Could not set the India filter ({type(e).__name__}) - filtering India later.")

    def collect_links(self, page):
        """{job link: date listed on the board}"""
        page.goto(self.cfg["board_url"], wait_until="networkidle", timeout=90000)
        time.sleep(3)
        if INDIA_ONLY:
            self.apply_india_filter(page)

        links, stale_rounds = {}, 0
        while stale_rounds < 3:
            before = len(links)
            for a in page.query_selector_all("a[href]"):
                full = urljoin(page.url, a.get_attribute("href") or "")
                if re.search(r"/jobs?/", full) and "yello.co" in full:
                    key = full.split("#")[0]
                    if links.get(key) is None:
                        try:
                            links[key] = self.parse_listed_date(a.evaluate(EY_ROW_JS))
                        except Exception:
                            links[key] = None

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
            print(f"  links collected so far: {len(links)}")
        if not links:
            print("  No job links found - the board page may have changed.")
        return links

    # ---- step 2: one job ----
    def parse_job(self, page, url):
        page.goto(url, wait_until="networkidle", timeout=90000)
        time.sleep(1.5)
        lines = [l.strip() for l in page.inner_text("body").split("\n") if l.strip()]

        # header: Title / Job ID (numbers) / Location (e.g. "IND-Bengaluru")
        title, job_id, location, body_lines = "", "", "", lines
        hdr = next((i for i, l in enumerate(lines[:60]) if EY_JOBID_RE.match(l)), None)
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
            job_id = self.after_label(lines, ["job id", "job number", "requisition id",
                                              "req id", "job req id"])
        if not job_id:
            job_id = url.split("?")[0].rstrip("/").split("/")[-1]
        if not location:
            location = self.after_label(lines, ["location", "locations", "job location",
                                                "primary location"])

        posted_raw = self.after_label(lines, ["posted", "date posted", "posted on"])
        posted = self.parse_posted(posted_raw) if posted_raw else None

        qualification = self.section(body_lines, ["qualification", "qualifications", "education",
                                                  "to qualify for the role you must have"])
        skills = self.section(body_lines, ["skills", "required skills", "skills and attributes",
                                           "skills and attributes for success",
                                           "ideally, you'll also have"])
        description = self.description(body_lines) or self.section(
            body_lines, ["job description", "description", "the opportunity",
                         "your key responsibilities", "responsibilities"])
        if not description:
            description = clean(" ".join(body_lines))[:6000]

        return {"job_id": job_id, "title": title, "location": self.clean_location(location),
                "skills": skills, "qualification": qualification, "description": description,
                "posted": posted, "loc_text": location or " ".join(lines[:40])}

    def parse_with_retry(self, page, url):
        for attempt in range(RETRIES):
            try:
                return self.parse_job(page, url)
            except Exception as e:
                wait = 10 * (attempt + 1)
                print(f"  error ({type(e).__name__}), waiting {wait}s then retrying...")
                time.sleep(wait)
        print(f"  skip: {url}")
        return None

    def run(self, done, emit, keyword=None):
        cutoff = datetime.now() - timedelta(days=self.days_back) if self.days_back else None
        with browser_page(self.headless) as (ctx, page):
            links = self.collect_links(page)
            todo = [u for u, d in links.items()
                    if u not in done and (cutoff is None or d is None or d >= cutoff)]
            print(f"  {len(links)} links | {len(todo)} new jobs to open")
            for i, url in enumerate(todo, 1):
                f = self.parse_with_retry(page, url)
                if f is None:
                    continue
                if INDIA_ONLY and not looks_india(f["loc_text"]):
                    self.bump("not India")
                    continue
                posted = links.get(url) or f["posted"]          # the board date is more reliable
                row = make_row(self.name, job_id=f["job_id"], title=f["title"],
                               location=f["location"], skills=f["skills"],
                               posted_date=iso(posted), job_link=url,
                               description=f["description"], qualification=f["qualification"])
                if self.accept(row):
                    emit(row)
                    print(f"  [{i}/{len(todo)}] {row['job_id']} - {row['title']} | "
                          f"{row['location']} | {row['posted_date']}")
                pause(self.cfg["page_delay"])


# ------------------------------- Deloitte -------------------------------
DL_DESC_HEADINGS = [
    "job description", "description", "about the role", "role overview", "overview",
    "your role", "your role and responsibilities", "role and responsibilities",
    "responsibilities", "key responsibilities", "your work profile", "the team",
    "work you'll do", "the work you'll do", "what you'll do",
]
DL_DESC_FALLBACK = ["job summary"]
DL_QUAL_HEADINGS = [
    "qualifications", "qualification", "education", "educational qualification",
    "educational qualifications", "required qualifications", "your qualifications",
    "minimum qualifications", "preferred qualifications", "desired qualifications",
    "eligibility", "eligibility criteria", "academic qualification",
]
DL_SKILL_HEADINGS = [
    "skills", "key skills", "technical skills", "required skills", "skills required",
    "preferred skills", "skills and attributes", "must have skills",
    "good to have skills", "skill set", "your skills", "core skills",
]
DL_SKILL_FALLBACK = ["key skills required"]
DL_EXP_HEADINGS = [
    "experience", "experience required", "required experience", "years of experience",
    "work experience", "total experience", "relevant experience", "minimum experience",
    "experience level", "experience range", "experience needed",
]
DL_OTHER_HEADINGS = [
    "location and way of working", "location", "how you'll grow", "how you will grow",
    "benefits", "what impact will you make", "our purpose", "recruiting tips",
    "our culture", "why deloitte", "about deloitte", "an inclusive culture",
    "next steps", "apply",
]
DL_DESC_N = {norm(h) for h in DL_DESC_HEADINGS}
DL_DESC_FALLBACK_N = {norm(h) for h in DL_DESC_FALLBACK}
DL_QUAL_N = {norm(h) for h in DL_QUAL_HEADINGS}
DL_SKILL_N = {norm(h) for h in DL_SKILL_HEADINGS}
DL_SKILL_FALLBACK_N = {norm(h) for h in DL_SKILL_FALLBACK}
DL_EXP_N = {norm(h) for h in DL_EXP_HEADINGS}
DL_OTHER_N = {norm(h) for h in DL_OTHER_HEADINGS}
DL_ALL_N = (DL_DESC_N | DL_DESC_FALLBACK_N | DL_QUAL_N | DL_SKILL_N | DL_SKILL_FALLBACK_N
            | DL_EXP_N | DL_OTHER_N)
DL_DESC_STOP_N = DL_QUAL_N | DL_SKILL_N | DL_SKILL_FALLBACK_N | DL_OTHER_N
DL_INLINE_RE = re.compile(r"^([A-Za-z][A-Za-z&'\u2019/ \-]{2,60}?)\s*[:\uFF1A]\s*(\S.*)$")
DL_EDU_RE = re.compile(r"\b(bachelor|b\.?\s?e\b|b\.?\s?tech|m\.?\s?tech|master|mba|graduate|"
                       r"graduation|degree|diploma|post[- ]?graduate|chartered accountant)", re.I)
DL_FILLED_RE = re.compile(r"this position has been filled|position is no longer available", re.I)
DL_EXP_RE = re.compile(r"(\d+\s*(?:\+|[-\u2013]|to)\s*\d*\s*\+?\s*(?:years?|yrs?)|\d+\+?\s*(?:years?|yrs?))", re.I)
DL_DESC_SELECTORS = ['[data-careersite-propertyid="description"]', '.jobdescription',
                     '[itemprop="description"]', '#job-description']
# One row per job in the list table: link, location, date
DL_LIST_JS = r"""() => {
  let anchors = Array.from(document.querySelectorAll('tr a[href*="/job/"]'));
  if (!anchors.length) anchors = Array.from(document.querySelectorAll('a[href*="/job/"]'));
  const seen = new Set(), rows = [];
  anchors.forEach(a => {
    const href = a.href.split('#')[0];
    if (seen.has(href)) return;
    seen.add(href);
    const box = a.closest('tr') || a.closest('li') || a.parentElement;
    const pick = sel => { const e = box && box.querySelector(sel); return e ? e.textContent.trim() : ''; };
    rows.push({href: href, title: a.textContent.trim(),
               loc: pick('.jobLocation'), date: pick('.jobDate'),
               text: box ? box.textContent.replace(/\s+/g, ' ').trim() : ''});
  });
  return rows;
}"""


class DeloitteScraper(Scraper):
    """
    SAP SuccessFactors site (browser).
      1. list pages newest-first (the site's own ?q= search handles the keyword);
         stop once a whole page is older than days_back
      2. open each job for ID, location, skills, qualification, experience, description
    """
    name = "deloitte"
    key = "job_link"

    def __init__(self, cfg=DELOITTE):
        self.cfg = cfg
        self.checked = set()          # jobs already opened in this run (several keywords)

    # ---- text helpers ----
    @staticmethod
    def clean_location(loc):
        """'Delhi, IN' -> 'Delhi'"""
        return re.sub(r",\s*(IN|India)\s*$", "", clean(loc), flags=re.I).strip()

    @staticmethod
    def expand_inline(lines):
        """'Key skills required: Python' -> 'Key skills required' + 'Python'."""
        out = []
        for l in lines:
            m = DL_INLINE_RE.match(l)
            if m and norm(m.group(1)) in DL_ALL_N:
                out += [m.group(1).strip(), m.group(2).strip()]
            else:
                out.append(l)
        return out

    @staticmethod
    def section(lines, start_set):
        """Lines from a heading up to the next heading."""
        out, capturing = [], False
        for line in lines:
            low = norm(line)
            if not capturing:
                if low in start_set:
                    capturing = True
                continue
            if low in DL_ALL_N and low not in start_set:
                break
            out.append(line.strip())
        return clean(" ".join(out))

    def skills(self, lines):
        return self.section(lines, DL_SKILL_N) or self.section(lines, DL_SKILL_FALLBACK_N)

    def experience(self, lines):
        """Experience heading text, or a '3-5 years' pattern."""
        sec = self.section(lines, DL_EXP_N)
        if sec:
            if len(sec) <= 250:
                return sec
            m = DL_EXP_RE.search(sec)
            if m:
                return clean(m.group(1))
        for l in lines:
            if "experience" in l.lower() and len(l) < 400:
                m = DL_EXP_RE.search(l)
                if m:
                    return clean(m.group(1))
        return ""

    def description(self, lines):
        """Description heading -> up to Qualification/Skills; else 'Job Summary'; else the page."""
        start = next((i for i, l in enumerate(lines) if norm(l) in DL_DESC_N), None)
        if start is None:
            summary = self.section(lines, DL_DESC_FALLBACK_N)
            if summary:
                return summary
        body = lines[start + 1:] if start is not None else lines
        out = []
        for line in body:
            if norm(line) in DL_DESC_STOP_N:
                break
            out.append(line.strip())
        return clean(" ".join(out))

    @staticmethod
    def parse_listed_date(text):
        """'Oct 26, 2026' (or 10/26/26) -> datetime"""
        t = text or ""
        m = re.search(r"[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4}", t) or re.search(r"\d{1,2}/\d{1,2}/\d{2,4}", t)
        if not m:
            return None
        try:
            return dateparser.parse(m.group(0), dayfirst=False)
        except Exception:
            return None

    # ---- step 1: links ----
    def list_page_url(self, offset, keyword):
        base = self.cfg["list_url"].rstrip("/") + "/"
        path = base if offset == 0 else f"{base}{offset}/"
        return path + "?" + urlencode({"q": keyword or "", "sortColumn": "referencedate",
                                       "sortDirection": "desc"})

    @staticmethod
    def accept_cookies(page):
        try:
            page.get_by_text("Accept All Cookies", exact=True).first.click(timeout=3000)
            time.sleep(1)
        except Exception:
            pass

    def collect_links(self, page, cutoff, keyword):
        """{job link: (list location, list date)}; stops when a page is entirely older than cutoff."""
        links, offset, total, cookies_done = {}, 0, None, False
        while True:
            page.goto(self.list_page_url(offset, keyword), wait_until="networkidle", timeout=90000)
            if not cookies_done:
                self.accept_cookies(page)
                cookies_done = True
            if total is None:
                body = page.inner_text("body")
                m = (re.search(r"of\s*(\d[\d,]*)\s*Page", body, re.I)
                     or re.search(r"Results\s+\d+\s*[\u2013-]\s*\d+\s+of\s+(\d[\d,]*)", body, re.I))
                if m:
                    total = int(m.group(1).replace(",", ""))
                    print(f"  Jobs on the site: {total}")

            rows = page.evaluate(DL_LIST_JS)
            if not rows:
                break
            new, old_ones = 0, 0
            for r in rows:
                url = urljoin(page.url, r["href"]).split("#")[0]
                if url in links:
                    continue
                loc = clean(r["loc"])
                if not loc:
                    m = re.search(r"([A-Za-z][A-Za-z .&'()/\-]*,\s*IN)\b", r["text"])
                    loc = m.group(1) if m else ""
                d = self.parse_listed_date(r["date"] or r["text"])
                links[url] = (loc, d)
                new += 1
                if cutoff and d and d < cutoff:
                    old_ones += 1
            print(f"  links collected so far: {len(links)} (offset {offset})")

            if new == 0:
                break
            if cutoff and old_ones == len(rows):       # whole page is old -> newest-first, so stop
                break
            offset += self.cfg["page_size"]
            if total is not None and offset >= total:
                break
            pause(self.cfg["page_delay"])
        return links

    # ---- step 2: one job ----
    def parse_job(self, page, url, listed_loc, listed_date):
        page.goto(url, wait_until="networkidle", timeout=90000)
        time.sleep(1)
        body = page.inner_text("body")
        if DL_FILLED_RE.search(body):
            return {"filled": True}

        title = ""
        for sel in ['[data-careersite-propertyid="title"]', 'h1', '.jobTitle']:
            el = page.query_selector(sel)
            if el:
                title = clean(el.inner_text())
                if title:
                    break
        if not title:
            title = clean(re.sub(r"\s*Job Details\s*\|.*$", "", page.title()))

        desc_text = ""
        for sel in DL_DESC_SELECTORS:
            el = page.query_selector(sel)
            if el:
                t = el.inner_text()
                if len(t.strip()) > 150:
                    desc_text = t
                    break
        lines = [l.strip() for l in (desc_text or body).split("\n") if l.strip()]
        lines = self.expand_inline(lines)

        location = listed_loc
        if not location:
            for sel in ['.jobGeoLocation', '[data-careersite-propertyid="location"]',
                        '[itemprop="jobLocation"]']:
                el = page.query_selector(sel)
                if el and clean(el.inner_text()):
                    location = clean(el.inner_text())
                    break

        posted = listed_date
        if not posted:
            el = page.query_selector('meta[itemprop="datePosted"]')
            if el and el.get_attribute("content"):
                try:
                    posted = dateparser.parse(el.get_attribute("content"))
                except Exception:
                    posted = None

        m = re.search(r"/(\d+)/?(?:\?.*)?$", url)
        job_id = m.group(1) if m else url.rstrip("/").split("/")[-1]

        description = self.description(lines)
        qualification = self.section(lines, DL_QUAL_N)
        skills = self.skills(lines)
        experience = self.experience(lines)
        if not qualification:                                  # no heading -> look for degree lines
            edu = [l for l in lines if DL_EDU_RE.search(l) and len(l) < 300][:2]
            qualification = clean(" ".join(edu))
        if not description:
            description = clean(" ".join(lines))[:6000]

        return {"title": title, "location": self.clean_location(location), "loc_text": location,
                "skills": skills, "qualification": qualification, "experience": experience,
                "job_id": job_id, "description": description, "posted": posted}

    def parse_with_retry(self, page, url, listed_loc, listed_date):
        for attempt in range(RETRIES):
            try:
                return self.parse_job(page, url, listed_loc, listed_date)
            except Exception as e:
                wait = 10 * (attempt + 1)
                print(f"  error ({type(e).__name__}), waiting {wait}s then retrying...")
                time.sleep(wait)
        print(f"  skip: {url}")
        return None

    def run(self, done, emit, keyword=None):
        cutoff = datetime.now() - timedelta(days=self.days_back) if self.days_back else None
        with browser_page(self.headless) as (ctx, page):
            links = self.collect_links(page, cutoff, keyword)
            todo = [u for u, (loc, d) in links.items()
                    if u not in done and u not in self.checked
                    and (cutoff is None or d is None or d >= cutoff)
                    and not (INDIA_ONLY and links[u][0] and not looks_india(links[u][0]))]
            print(f"  {len(links)} links | {len(todo)} new jobs to open")
            for i, url in enumerate(todo, 1):
                self.checked.add(url)
                listed_loc, listed_date = links[url]
                f = self.parse_with_retry(page, url, listed_loc, listed_date)
                if f is None:
                    continue
                if f.get("filled"):
                    self.bump("position filled")
                    pause(self.cfg["page_delay"])
                    continue
                if INDIA_ONLY and not looks_india(f["loc_text"]):
                    self.bump("not India")
                    continue
                row = make_row(self.name, job_id=f["job_id"], title=f["title"],
                               location=f["location"], experience_text=f["experience"],
                               skills=f["skills"], posted_date=iso(f["posted"]), job_link=url,
                               description=f["description"], qualification=f["qualification"])
                if self.accept(row):
                    emit(row)
                    print(f"  [{i}/{len(todo)}] {row['job_id']} - {row['title']} | "
                          f"{row['location']} | {row['posted_date']}")
                pause(self.cfg["page_delay"])


# -------------------- Zensar + Sonata (card-list sites) -----------------
CARD_LABELS_COMMON = [
    "job id", "job code", "requisition id", "requisition code", "updated date",
    "posted on", "posted date", "date posted", "post date", "location", "locations",
    "experience", "years of experience", "skills", "key skills", "skill set",
    "primary skills", "required skills", "skills required", "technical skills",
    "mandatory skills", "mandatory skill", "secondary skills", "good to have",
    "good to have skills", "nice to have", "qualification", "qualifications",
    "education", "educational qualification", "job description", "description",
    "responsibilities", "roles and responsibilities", "requirements",
    "apply", "apply now", "share", "department", "employment type",
    "employee type", "job type", "job snapshot", "share the opportunity",
]
SKILL_LABELS = ["mandatory skills", "mandatory skill", "key skills", "required skills",
                "skills required", "primary skills", "technical skills", "skill set", "skills"]

# (display name, regex, case-insensitive?)
DEGREES = [
    ("B.Sc", r"\bb\.?\s?sc\b", True),
    ("B.E", r"\bB\.E\b|\bBE\b", False),          # case-sensitive: avoid the word "be"
    ("B.Tech", r"\bb\.?\s?tech\b", True),
    ("BCA", r"\bbca\b", True),
    ("B.Com", r"\bb\.?\s?com\b", True),
    ("BBA", r"\bbba\b", True),
    ("M.Sc", r"\bm\.?\s?sc\b", True),
    ("M.E", r"\bM\.E\b", False),
    ("M.Tech", r"\bm\.?\s?tech\b", True),
    ("MCA", r"\bmca\b", True),
    ("M.Com", r"\bm\.?\s?com\b", True),
    ("MBA", r"\bmba\b", True),
    ("PhD", r"\bph\.?\s?d\b", True),
    ("Diploma", r"\bdiploma\b", True),
]


def card_clean_location(loc):
    loc = clean(loc)
    loc = loc.replace("..+", "")
    loc = re.sub(r"\s*\+\s*\d+\s*$", "", loc)    # "..+ 1" removed
    return loc.lstrip("-=+@ ").strip()           # no Excel #NAME? problems


def card_grab(text, labels, stop_labels):
    """Text after any label, until the next known label."""
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    low = [l.lower().rstrip(":") for l in lines]
    for lab in labels:
        for i, l in enumerate(lines):
            ll = low[i]
            if ll.startswith(lab + ":") or ll.startswith(lab + " :"):
                val = l.split(":", 1)[1].strip()
                if val:
                    return clean(val)
            if ll == lab:
                out = []
                for j in range(i + 1, len(lines)):
                    if low[j] in stop_labels or any(low[j].startswith(s + ":") for s in stop_labels):
                        break
                    out.append(lines[j])
                if out:
                    return clean(" ".join(out))
    return ""


def card_grab_first(text, labels):
    """Label on one line, value on the NEXT line only."""
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    low = [l.lower().rstrip(":") for l in lines]
    for lab in labels:
        for i, ll in enumerate(low):
            if ll == lab and i + 1 < len(lines):
                return clean(lines[i + 1])
            if ll.startswith(lab + ":"):
                val = lines[i].split(":", 1)[1].strip()
                if val:
                    return clean(val)
    return ""


class CardScraper(Scraper):
    """
    Shared logic for career sites that show job cards with a 'Show more' button.
    It uses the async browser (several job pages are opened in parallel).
      1. open the list, click 'Show more' until every card is loaded
      2. open each new card's page and let extract() (site specific) read the details
    The sites have no keyword URL, so every card is filtered here.
    Subclasses set the class attributes below and implement parse_card() / extract().
    """
    key = "job_link"
    server_search = False
    cfg = None
    job_sel = ""
    more_pattern = None
    cards_js = ""
    date_formats = ()
    prefilter_india = False       # skip cards whose text has no 'india' before opening them

    def __init__(self, cfg):
        self.cfg = cfg

    # ---- helpers ----
    def parse_date(self, s):
        s = clean(s)
        for fmt in self.date_formats:
            try:
                return datetime.strptime(s, fmt)
            except ValueError:
                pass
        m = re.search(r"(\d+)\s+day", s.lower())
        if m:
            return datetime.now() - timedelta(days=int(m.group(1)))
        if "today" in s.lower():
            return datetime.now()
        if "yesterday" in s.lower():
            return datetime.now() - timedelta(days=1)
        return None

    def parse_card(self, card):
        """-> (location, experience, date text) as shown on the list card."""
        raise NotImplementedError

    def extract(self, text, card, link, list_loc, list_exp, card_date):
        """-> dict(job_id, location, post_date, experience, skills, qualification, description)
        or None to skip the job (e.g. not India)."""
        raise NotImplementedError

    # ---- step 1: list ----
    async def count_jobs(self, page):
        return await page.locator(self.job_sel).evaluate_all(
            "els => new Set(els.map(e => e.href)).size")

    async def collect_cards(self, page):
        print(f"  Opening {self.name} list page...")
        await page.goto(self.cfg["list_url"], timeout=self.cfg["page_timeout_ms"],
                        wait_until="domcontentloaded")
        try:
            await page.wait_for_selector(self.job_sel, timeout=60000)
        except Exception:
            print("  No job cards appeared. Check the list URL / site structure.")
            return []

        for sel in ["text=/accept all/i", "text=/^accept$/i", "text=/i agree/i"]:
            try:
                b = page.locator(sel).first
                if await b.count() and await b.is_visible():
                    await b.click()
                    break
            except Exception:
                pass

        stuck = 0
        for _ in range(self.cfg["max_load_more"]):
            count = await self.count_jobs(page)
            print(f"  jobs loaded: {count}")
            btn = page.get_by_role("button", name=self.more_pattern).or_(
                page.get_by_text(self.more_pattern)).first
            if not await btn.count() or not await btn.is_visible():
                break
            try:
                await btn.scroll_into_view_if_needed()
                await btn.click()
            except Exception:
                break
            await page.wait_for_timeout(2000)
            if await self.count_jobs(page) == count:
                stuck += 1
                if stuck >= 2:
                    break
            else:
                stuck = 0

        cards = await page.evaluate(self.cards_js)
        return [c for c in cards if c["title"] and c["title"].lower() != "apply now"]

    # ---- step 2: one job ----
    async def scrape_detail(self, context, card):
        link = card["link"]
        list_loc, list_exp, card_date = self.parse_card(card)
        for attempt in range(1, RETRIES + 1):
            page = await context.new_page()
            try:
                await page.goto(link, timeout=self.cfg["page_timeout_ms"],
                                wait_until="domcontentloaded")
                await page.wait_for_timeout(5000)
                try:
                    await page.wait_for_selector("h1, h2, h3", timeout=20000)
                except Exception:
                    pass
                text = await page.evaluate("document.body.innerText")
                f = self.extract(text, card, link, list_loc, list_exp, card_date)
                if f is None:
                    self.bump("not India")
                    return None
                posted = iso(self.parse_date(f["post_date"]))
                return make_row(self.name, job_id=f["job_id"], title=card["title"],
                                location=f["location"], experience_text=f["experience"],
                                skills=f["skills"], posted_date=posted, job_link=link,
                                description=f["description"], qualification=f["qualification"])
            except Exception as e:
                print(f"  retry {attempt}/{RETRIES} for {link}: {str(e)[:100]}")
                await asyncio.sleep(2)
            finally:
                await page.close()
        return None

    def pick_cards(self, cards, done):
        """Which cards are worth opening (new, India, in date range, title matches)."""
        todo = []
        for c in cards:
            if c["link"] in done:
                continue
            if self.prefilter_india and "india" not in c["text"].lower():
                self.bump("not India")
                continue
            _, _, card_date = self.parse_card(c)
            if card_date and not is_recent(iso(self.parse_date(card_date)), self.days_back):
                self.bump(f"older than {self.days_back} days")
                continue
            if self.cfg["open_only_title_matches"] and find_keyword(c["title"]) is None:
                self.bump("title has no keyword")
                continue
            todo.append(c)
        return todo

    async def run_async(self, done, emit):
        state = {"limit": False, "saved": 0}
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=self.headless)
            context = await browser.new_context(user_agent=USER_AGENT,
                                                viewport={"width": 1366, "height": 900})
            try:
                list_page = await context.new_page()
                cards = await self.collect_cards(list_page)
                await list_page.close()

                todo = self.pick_cards(cards, done)
                print(f"  {len(cards)} jobs on the site | {len(todo)} to open")

                sem = asyncio.Semaphore(self.cfg["concurrency"])

                async def worker(card):
                    if state["limit"]:
                        return
                    async with sem:
                        if state["limit"]:
                            return
                        row = await self.scrape_detail(context, card)
                        if row and self.accept(row):
                            try:
                                emit(row)
                            except LimitReached:
                                state["limit"] = True
                                return
                            state["saved"] += 1
                            print(f"  [{state['saved']}] {row['title']} | {row['location']} | "
                                  f"{row['posted_date']}")

                await asyncio.gather(*(worker(c) for c in todo))
            finally:
                await browser.close()
        if state["limit"]:
            raise LimitReached()

    def run(self, done, emit, keyword=None):
        asyncio.run(self.run_async(done, emit))


class ZensarScraper(CardScraper):
    """Zensar careers on Oracle Cloud (cards show 'Posting Date MM/DD/YYYY')."""
    name = "zensar"
    job_sel = "a[href*='/job/']"
    more_pattern = re.compile(r"show more", re.I)
    date_formats = ("%m/%d/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d %b %Y", "%d-%b-%Y", "%b %d, %Y",
                    "%B %d, %Y", "%d %B %Y", "%d %b, %Y", "%d/%m/%Y")
    cards_js = r"""() => {
        const seen = new Set(), out = [];
        document.querySelectorAll("a[href*='/job/']").forEach(a => {
            if (seen.has(a.href)) return;
            seen.add(a.href);
            // walk up to the tile that contains "Posting Date"
            let el = a, tile = null;
            for (let i = 0; i < 8 && el.parentElement; i++) {
                el = el.parentElement;
                if ((el.innerText || '').includes('Posting Date')) { tile = el; break; }
            }
            const tileText = tile ? tile.innerText : '';
            const firstLine = tileText.split('\n').map(s => s.trim()).filter(Boolean)[0] || '';
            const title = ((a.innerText || '').trim().split('\n')[0])
                          || a.getAttribute('aria-label') || a.title || firstLine;
            out.push({title: (title || '').trim(), link: a.href,
                      text: tileText || (a.innerText || '')});
        });
        return out;
    }"""
    LABELS = CARD_LABELS_COMMON + [
        "posting date", "primary location", "other locations", "job identification",
        "job category", "job schedule", "job shift", "similar jobs", "about us", "about the job"]
    DESC_LABELS = ("job description", "description", "responsibilities",
                   "roles and responsibilities", "about the job")

    def __init__(self, cfg=ZENSAR):
        super().__init__(cfg)

    def parse_card(self, card):
        """Card line looks like: 'Pune, Maharashtra, India • Posting Date 12/08/2026'"""
        text = card["text"]
        lines = [l.strip() for l in text.split("\n") if l.strip()]
        location = ""
        for l in lines:
            if l == card["title"]:
                continue
            head = l.split("•")[0].strip()
            if "posting date" in head.lower():
                continue
            if re.search(r",\s*[A-Za-z .]+$", head) and len(head) < 120:
                location = head
                break
        exp = ""
        m = re.search(r"(\d+\s*-\s*\d+\s*Years?\s*Exp\.?|\d+\+?\s*Years?\s*Exp\.?)", text, re.I)
        if m:
            exp = clean(m.group(1))
        m = re.search(r"Posting\s*Date\s*(\d{1,2}/\d{1,2}/\d{4})", text, re.I)
        return location, exp, (m.group(1) if m else "")

    @staticmethod
    def extract_experience(*sources):
        """Only number + 'years', e.g. '3-5 years' or '5+ years'."""
        pat = re.compile(r"(\d{1,2}\s*(?:-|–|to)\s*\d{1,2}\s*\+?|\d{1,2}\s*\+?)\s*(?:years?|yrs?)\b", re.I)
        for src in sources:
            if not src:
                continue
            m = pat.search(src)
            if m:
                num = re.sub(r"\s+", "", m.group(1))
                num = re.sub(r"(?i)to|–", "-", num)
                return f"{num} years"
        return ""

    @staticmethod
    def extract_qualification(text):
        """Only degree names, e.g. 'B.Sc, B.E, B.Tech'."""
        if not text:
            return ""
        found = []
        for name, pat, ci in DEGREES:
            m = re.search(pat, text, re.I if ci else 0)
            if m:
                found.append((m.start(), name))
        found.sort()
        names = [n for _, n in found]
        if not names:
            if re.search(r"\bmaster", text, re.I):
                names.append("Master's degree")
            elif re.search(r"\bbachelor", text, re.I):
                names.append("Bachelor's degree")
        return ", ".join(names)

    def extract(self, text, card, link, list_loc, list_exp, card_date):
        post_date = card_grab_first(text, ["posting date", "updated date", "posted on",
                                           "posted date", "date posted", "post date"]) or card_date
        post_date = re.sub(r",?\s*\d{1,2}:\d{2}.*$", "", post_date).strip()    # drop the time

        job_id = (card_grab_first(text, ["job id", "job code", "requisition id"])
                  or re.sub(r"\D", "", link.rstrip("/").split("/job/")[-1].split("/")[0].split("?")[0])
                  or link.rstrip("/").split("/")[-1])
        location = card_clean_location(
            card_grab_first(text, ["primary location", "location", "locations"]) or list_loc)

        experience = self.extract_experience(
            card_grab(text, ["experience", "years of experience"], self.LABELS), list_exp, text)

        skills = card_grab(text, SKILL_LABELS, self.LABELS)
        if not skills:
            m = re.search(r"(?:mandatory skills?|key skills required|skills required)\s*:?\s*(.+)",
                          text, re.I)
            if m:
                skills = clean(m.group(1))

        qual_text = card_grab(text, ["educational qualification", "qualification",
                                     "qualifications", "education"], self.LABELS)
        qualification = self.extract_qualification(qual_text) or self.extract_qualification(text)

        description = card_grab(text, ["job description", "description", "about the job",
                                       "responsibilities", "roles and responsibilities"],
                                [l for l in self.LABELS if l not in self.DESC_LABELS])
        if not description:
            description = clean(text)

        if INDIA_ONLY and "india" not in (location + " " + card["text"] + " " + text[:3000]).lower():
            return None
        return {"job_id": job_id, "location": location, "post_date": post_date,
                "experience": experience,
                "skills": shorten(skills, CARD_SKILLS_MAX_CHARS),
                "qualification": qualification,
                "description": shorten(description, CARD_DESC_MAX_CHARS)}


class SonataScraper(CardScraper):
    """Sonata Software careers ('Show more roles' button, 'Job Snapshot' fields on the job page)."""
    name = "sonata"
    job_sel = "a[href*='jobDetails']"
    more_pattern = re.compile(r"show more roles", re.I)
    prefilter_india = True
    date_formats = ("%d-%m-%Y", "%d/%m/%Y", "%d %b %Y", "%d-%b-%Y", "%b %d, %Y",
                    "%B %d, %Y", "%Y-%m-%d", "%d %B %Y", "%d %b, %Y")
    cards_js = r"""() => {
        const seen = new Set(), out = [];
        document.querySelectorAll("a[href*='jobDetails']").forEach(a => {
            if (seen.has(a.href)) return;
            seen.add(a.href);
            const li = a.closest('li') || a.parentElement.parentElement;
            out.push({title: (a.innerText || '').trim(), link: a.href,
                      text: li ? li.innerText : ''});
        });
        return out;
    }"""
    LABELS = CARD_LABELS_COMMON
    DESC_LABELS = ("job description", "description", "responsibilities",
                   "roles and responsibilities")

    def __init__(self, cfg=SONATA):
        super().__init__(cfg)

    def parse_card(self, card):
        text = card["text"]
        lines = [l.strip() for l in text.split("\n") if l.strip()]
        location = ""
        for l in lines:
            if re.search(r",\s*[A-Za-z .]+$", l) and "exp" not in l.lower() and len(l) < 120:
                location = l
                break
        exp = ""
        m = re.search(r"(\d+\s*-\s*\d+\s*Years?\s*Exp\.?|\d+\+?\s*Years?\s*Exp\.?)", text, re.I)
        if m:
            exp = clean(m.group(1))
        return location, exp, ""

    def extract(self, text, card, link, list_loc, list_exp, card_date):
        post_date = card_grab_first(text, ["updated date", "posted on", "posted date",
                                           "date posted", "post date"])
        job_id = (card_grab_first(text, ["job id", "job code", "requisition id"])
                  or link.rstrip("/").split("/")[-1])
        location = card_clean_location(card_grab_first(text, ["location", "locations"]) or list_loc)
        experience = card_grab(text, ["experience", "years of experience"], self.LABELS) or list_exp

        skills = card_grab(text, SKILL_LABELS, self.LABELS)
        if not skills:
            m = re.search(r"(?:mandatory skills?|key skills required|skills required)\s*:?\s*(.+)",
                          text, re.I)
            if m:
                skills = clean(m.group(1))

        qualification = card_grab(text, ["educational qualification", "qualification",
                                         "qualifications", "education"], self.LABELS)
        if not qualification:
            m = re.search(r"([^.\n]*(?:bachelor|b\.?e\b|b\.?tech|master|m\.?tech|mba|degree)[^.\n]*)",
                          text, re.I)
            if m:
                qualification = clean(m.group(1))[:300]

        description = card_grab(text, ["job description", "description", "responsibilities",
                                       "roles and responsibilities"],
                                [l for l in self.LABELS if l not in self.DESC_LABELS])
        if not description:
            description = clean(text)

        if INDIA_ONLY and "india" not in (location + " " + card["text"]).lower():
            return None
        return {"job_id": job_id, "location": location, "post_date": post_date,
                "experience": experience,
                "skills": shorten(skills, CARD_SKILLS_MAX_CHARS),
                "qualification": qualification,
                "description": shorten(description, CARD_DESC_MAX_CHARS)}


# ============================== 5. DATABASE ==============================
class Database:
    """
    SQLite database (jobs.db). Same rows as the CSV files.
    PRIMARY KEY (source, job_id): saving the same job again updates it, never duplicates it.
    """
    INT_COLS = ("min_experience", "max_experience")

    def __init__(self, path=DB_PATH, table=DB_TABLE):
        self.table = table
        self.conn = sqlite3.connect(path)
        col_defs = ", ".join(f"{c} {'INTEGER' if c in self.INT_COLS else 'TEXT'}" for c in COLUMNS)
        create = f"CREATE TABLE IF NOT EXISTS {table} ({col_defs}, PRIMARY KEY (source, job_id))"
        self.conn.execute(create)
        self._repair_old_table(create)
        existing = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
        for c in COLUMNS:                    # an older jobs.db may lack a newer column
            if c not in existing:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {c} "
                                  f"{'INTEGER' if c in self.INT_COLS else 'TEXT'}")
        self.conn.commit()
        updates = ", ".join(f"{c}=excluded.{c}" for c in COLUMNS if c not in ("source", "job_id"))
        self.sql = (f"INSERT INTO {table} ({', '.join(COLUMNS)}) "
                    f"VALUES ({', '.join('?' * len(COLUMNS))}) "
                    f"ON CONFLICT(source, job_id) DO UPDATE SET {updates}")

    def _repair_old_table(self, create):
        """
        An older jobs.db may have a table without the (source, job_id) key, which makes saving fail.
        Keep that table under a new name and copy its rows into a correctly built one.
        """
        t = self.table
        for idx in self.conn.execute(f"PRAGMA index_list({t})").fetchall():
            cols = {r[2] for r in self.conn.execute(f"PRAGMA index_info('{idx[1]}')")}
            if idx[2] and not idx[4] and cols == {"source", "job_id"}:    # unique, not partial
                return
        backup = f"{t}_old_{datetime.now():%Y%m%d_%H%M%S}"
        old_cols = {r[1] for r in self.conn.execute(f"PRAGMA table_info({t})")}
        common = ", ".join(c for c in COLUMNS if c in old_cols)
        with self.conn:                       # all or nothing
            self.conn.execute("BEGIN")
            self.conn.execute(f"ALTER TABLE {t} RENAME TO {backup}")
            self.conn.execute(create)
            if common:
                self.conn.execute(f"INSERT OR REPLACE INTO {t} ({common}) "
                                  f"SELECT {common} FROM {backup}")
        print(f"  [info] old SQL table fixed; previous data is kept in table '{backup}'")

    def _values(self, row):
        out = []
        for c in COLUMNS:
            v = row.get(c, "")
            if c in self.INT_COLS:
                v = int(v) if str(v).strip().isdigit() else None
            out.append(v)
        return out

    def upsert(self, rows):
        skipped = [r for r in rows if not r.get("job_id")]
        if skipped:
            print(f"  [warn] {len(skipped)} rows have no job_id, so they are not saved in SQL")
        rows = [r for r in rows if r.get("job_id")]
        self.conn.executemany(self.sql, [self._values(r) for r in rows])
        self.conn.commit()

    def count(self):
        return self.conn.execute(f"SELECT COUNT(*) FROM {self.table}").fetchone()[0]

    def close(self):
        self.conn.close()


# ================================ 6. MAIN ================================
SCRAPERS = {
    "genpact": GenpactScraper,
    "ey": EYScraper,
    "deloitte": DeloitteScraper,
    "zensar": ZensarScraper,
    "sonata": SonataScraper,
}


def run_one(name, keywords, db, limit=None, days=None):
    """One site: resume -> search each keyword -> save every row to merge_job.csv + SQL."""
    scraper = SCRAPERS[name]()
    scraper.days_back = days                    # your answer replaces each site's default
    store = Store(scraper)
    old = store.prepare()
    db.upsert(old.to_dict("records"))           # make sure SQL has everything the CSV has
    done = store.done_keys()
    print(f"\n===== {name.upper()} =====  ({len(done)} jobs already saved)")

    count = {"new": 0}

    def emit(row):
        store.append(row)                       # CSV
        db.upsert([row])                        # SQL
        done.add(row[scraper.key])
        count["new"] += 1
        if limit and count["new"] >= limit:
            raise LimitReached()

    # sites with their own search run once per keyword; the others run once (local filter)
    terms = keywords if scraper.server_search and keywords else [None]
    try:
        for term in terms:
            print(f"  --- searching: {term or ', '.join(keywords) or 'all jobs'} ---")
            scraper.run(done, emit, term)
    except LimitReached:
        print(f"  Reached --limit {limit}, stopping this site.")
    except Exception as e:                      # one site failing must not stop the others
        print(f"  [{name} failed] {type(e).__name__}: {e}")
    finally:
        df = store.finalize()
    stats = scraper.__dict__.get("stats", {})
    if stats:
        print("  skipped: " + ", ".join(f"{n} {why}" for why, n in stats.items()))
    print(f"  {name}: {count['new']} new rows, {len(df)} total -> {store.path}")
    return count["new"]


def saved_rows(path):
    """All rows of one saved CSV (empty list if the file is missing or empty)."""
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return []
    df = pd.read_csv(path, dtype=str, encoding="utf-8-sig").fillna("")
    df = df.loc[:, ~df.columns.duplicated()]
    return df.reindex(columns=COLUMNS, fill_value="").to_dict("records")


def write_csv(df, path):
    try:
        df.to_csv(path, index=False, encoding="utf-8-sig")
    except PermissionError:
        raise SystemExit(f"Close {path} in Excel first, then run again.")


def collect_into_merged_csv():
    """Copy jobs from the old CSV files into merge_job.csv (so none are lost)."""
    rows = saved_rows(MERGED_CSV)
    for path in OLD_CSVS:
        for row in saved_rows(path):
            if not row["source"] and path.endswith("_jobs.csv"):
                row["source"] = path[:-len("_jobs.csv")]
            rows.append(row)
    df = pd.DataFrame(rows, columns=COLUMNS)
    df = df.drop_duplicates(subset=["source", "job_id", "job_link"], keep="first")
    write_csv(df, MERGED_CSV)      # always written, so the header is in the right order


def sync_saved_jobs():
    """Runs at start-up: refresh the SQL database from merge_job.csv."""
    print("Updating SQL database...")
    collect_into_merged_csv()
    db = Database()
    try:
        db.upsert(saved_rows(MERGED_CSV))
        print(f"SQL database: {DB_PATH} (table '{DB_TABLE}') now has {db.count()} jobs\n")
    finally:
        db.close()


# Names you may type for each company (spaces/case/dashes are ignored)
COMPANY_ALIASES = {
    "genpact": "genpact", "gp": "genpact",
    "ey": "ey", "ernstyoung": "ey", "ernstandyoung": "ey", "yello": "ey",
    "deloitte": "deloitte", "dl": "deloitte",
    "zensar": "zensar",
    "sonata": "sonata", "sonatasoftware": "sonata",
}


def resolve_company(text):
    """'Genpact' / 'EY' / 'Sonata Software' -> internal name, or None if unknown. 'all' -> 'all'."""
    key = re.sub(r"[^a-z]", "", (text or "").lower())
    return "all" if key in ("all", "allcompany", "allcompanies") else COMPANY_ALIASES.get(key)


def ask_company():
    """Keep asking until a valid company name is typed."""
    options = "Genpact / EY / Deloitte / Zensar / Sonata"
    while True:
        text = input(f"Company to scrape ({options}): ")
        # at this question, all companies run only when you type "all company"
        name = None if text.strip().lower() == "all" else resolve_company(text)
        if name:
            return name
        print("  Sorry, I do not know that company. Please type one of the options.")


def main():
    ap = argparse.ArgumentParser(description="Scrape jobs from company career sites.")
    ap.add_argument("-c", "--company",
                    help="company name: genpact, ey, deloitte, zensar, sonata or all")
    ap.add_argument("-k", "--keyword",
                    help='job role / keyword, e.g. "data engineer" (comma-separate for several)')
    ap.add_argument("-d", "--days", type=int, default=None,
                    help="only jobs posted in the last N days (0 = no date limit)")
    ap.add_argument("--limit", type=int, default=None,
                    help="stop after N new jobs per company (for testing)")
    args = ap.parse_args()

    # 0. first bring merge_job.csv and SQL database up to date
    sync_saved_jobs()

    # 1. company
    if args.company:
        company = resolve_company(args.company)
        if not company:
            ap.error(f"unknown company '{args.company}'. Choose: genpact, ey, deloitte, "
                     f"zensar, sonata or all")
    else:
        company = ask_company()
    names = list(SCRAPERS) if company == "all" else [company]

    # 2. job role and days are asked just before each company starts (or taken from -k / -d)
    # job role and days come from config.py (-k / -d override them for one run)
    role = args.keyword if args.keyword is not None else JOB_ROLE
    KEYWORDS[:] = [k.strip() for k in role.split(",") if k.strip()]
    days = (args.days if args.days is not None else DEFAULT_DAYS) or None

    print(f"\nCompany: {', '.join(names)}  |  Job role: {', '.join(KEYWORDS) or 'all jobs'}  |  "
          f"Days: {days or 'all'}")

    # 4. run only the chosen scraper(s); every job goes to CSV and SQL
    db = Database()
    try:
        total = sum(run_one(name, KEYWORDS, db, args.limit, days)
                    for name in names)
        if total == 0:
            print("\nNo new jobs. Check the 'skipped:' lines above, or try a shorter job role.")
        print(f"\nSaved -> {MERGED_CSV} ({len(saved_rows(MERGED_CSV))} jobs)")
        print(f"SQL database: {DB_PATH} (table '{DB_TABLE}') now has {db.count()} jobs")
    finally:
        db.close()


if __name__ == "__main__":
    main()