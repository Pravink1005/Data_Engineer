"""
merge_jobs.py - Genpact + EY scraper output-ai oru CSV-aa merge pannum.
Scrapers-ai thodaadhu; avai uruvaakkiya CSV-gal mattum padikkum.
"""
import csv, re, sqlite3, sys
from datetime import date, datetime, timedelta

# ---------------- SETTINGS ----------------
GENPACT_FILE = "genpact_jobs_details.csv"
EY_FILE = "ey_job.csv"
OUTPUT_FILE = "merged_jobs.csv"
DB_FILE = "jobs.db"         # SQL database file (SQLite)
DB_TABLE = "jobs"
SAVE_TO_SQL = True          # True na CSV-oda sernthu SQL database-layum save aagum

LAST_N_DAYS = 365           # merge-la ore date window (None na filter illa)
KEEP_UNDATED = True         # date theriyaadha rows-ai vachukkanuma
FLATTEN_TEXT = True         # description/skills/qualification-la newline neekki ore line aakkum
GROUP_EY_CITIES = False     # True na: ore EY job pala city-la irundha ore row, locations "; " pottu
# ------------------------------------------

FINAL_FIELDS = ["source", "job_id", "job_name", "location", "posted_date",
                "experience",
                "skills", "qualification", "description", "job_link"]

CITY_MAP = {
    "bangalore": "Bengaluru", "bengaluru": "Bengaluru",
    "gurgaon": "Gurugram", "gurugram": "Gurugram",
    "bombay": "Mumbai", "madras": "Chennai", "calcutta": "Kolkata",
    "cochin": "Kochi", "thiruvananthapuram": "Trivandrum",
    "new delhi": "Delhi", "noida": "Noida",
}
# Genpact location = office address ("1401-G-India-Floor-1-to-12-Hafeezpet-Phoenix...").
# Munnaadi city peyar, appuram area peyar vachu city kandupidikkum. Theriyaadhadhu na raw address appadiye.
CITY_WORDS = [
    ("Bengaluru", ["bengaluru", "bangalore", "bangalor"]),
    ("Hyderabad", ["hyderabad", "hyde"]),
    ("Chennai", ["chennai"]),
    ("Pune", ["pune"]),
    ("Noida", ["noida"]),
    ("Gurugram", ["gurugram", "gurgaon"]),
    ("Mumbai", ["mumbai"]),
    ("Kolkata", ["kolkata", "calcutta"]),
    ("Jaipur", ["jaipur"]),
    ("Delhi", ["delhi"]),
    ("Kochi", ["kochi", "cochin"]),
    ("Trivandrum", ["trivandrum", "thiruvananthapuram"]),
    ("Coimbatore", ["coimbatore"]),
]
AREA_WORDS = [  # city peyar illaadha address-ukku area hints (venum na neengalum serkkalaam)
    ("Hyderabad", ["hafeezpet", "uppal", "gachibowli", "madhapur", "hitec"]),
    ("Chennai", ["porur", "sholinganallur", "siruseri", "taramani", "guindy"]),
    ("Pune", ["nyati", "kharadi", "hinjewadi", "yerwada", "viman"]),
    ("Mumbai", ["sakinaka", "andheri", "powai", "airoli", "raiaskaran", "rajaskaran"]),
    ("Bengaluru", ["whitefield", "bellandur", "electronic-city"]),
]
JUNK_ONLY = re.compile(r"^[\W_]*$")          # "____", "---", "." maathiri
JUNK_RUN = re.compile(r"[_\-=*]{3,}")        # text naduvula irukkura "______"


# ---------------- Helpers ----------------
QUAL_HEAD = re.compile(r"^qualifications( we seek)?( in you| for you)?\s*[!:.]*\s*", re.I)


def clean_text(value):
    t = (value or "").replace("\xa0", " ").strip()
    if JUNK_ONLY.match(t):
        return ""
    t = JUNK_RUN.sub(" ", t)
    if FLATTEN_TEXT:
        t = re.sub(r"\s*\n\s*", " ", t)
    return re.sub(r"[ \t]+", " ", t).strip()


def detect_city(text):
    t = (text or "").lower()
    for table in (CITY_WORDS, AREA_WORDS):
        for city, words in table:
            if any(w in t for w in words):
                return city
    return ""


def norm_location(loc):
    t = clean_text(loc)
    city = detect_city(t)
    if city:
        return city
    t = re.sub(r"^(\d+-?[A-Za-z]-)?(india|ind)\s*[-\u2013\u2014,:]+\s*", "", t, flags=re.I).strip()
    parts = [p.strip() for p in re.split(r"[;/]", t) if p.strip()]
    out = []
    for p in parts or [t]:
        p = CITY_MAP.get(p.lower(), p)
        if p and p not in out:
            out.append(p)
    return "; ".join(out)


def parse_date(value):
    t = (value or "").strip()
    if not t:
        return ""
    m = re.search(r"\d{4}-\d{2}-\d{2}", t)          # ISO (T time irundhaalum)
    if m:
        return m.group(0)
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%d %b %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(t, fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def genpact_job_id(link):
    """.../job/India---Bangalore/Data-Engineer_JR12345-1  ->  JR12345-1"""
    last = (link or "").split("?")[0].rstrip("/").split("/")[-1]
    return last.rsplit("_", 1)[-1] if "_" in last else ""


def read_csv(path):
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        print(f"  '{path}' kidaikkala - skip pannuren.")
        return []


def pick(row, *names):
    """Column peyar case/space/underscore verupaadu paarkkaama edukkum."""
    wanted = {re.sub(r"[\s_]+", "", n.lower()) for n in names}
    for k, v in row.items():
        if re.sub(r"[\s_]+", "", (k or "").lower()) in wanted:
            return v or ""
    return ""


# ---------------- Experience extraction ----------------
NUM = r"(\d{1,2})"
RANGE_RE = re.compile(NUM + r"\s*(?:-|\u2013|\u2014|to)\s*" + NUM + r"\s*\+?\s*(?:years?|yrs?)", re.I)
PLUS_RE = re.compile(NUM + r"\s*\+\s*(?:years?|yrs?)", re.I)
MIN_RE = re.compile(r"(?:minimum|min\.?|at least|atleast)\s*(?:of\s*)?" + NUM + r"\s*(?:years?|yrs?)", re.I)
PLAIN_RE = re.compile(NUM + r"\s*(?:years?|yrs?)", re.I)
FRESHER_RE = re.compile(r"\b(fresher|freshers|entry[- ]level|no (?:prior )?experience (?:is )?(?:required|needed))\b", re.I)


def _near_experience(text, start, end):
    window = text[max(0, start - 70): end + 70].lower()
    return "experience" in window or " exp" in window


def extract_experience(text):
    """Description/qualification text-la irundhu experience text edukkum (illa na "")."""
    t = text or ""
    for rx, kind in ((RANGE_RE, "range"), (PLUS_RE, "plus"), (MIN_RE, "plus"), (PLAIN_RE, "plain")):
        for m in rx.finditer(t):
            if not _near_experience(t, m.start(), m.end()):
                continue
            if kind == "range":
                lo, hi = int(m.group(1)), int(m.group(2))
                if lo <= hi <= 40:
                    return f"{lo}-{hi} years"
            else:
                n = int(m.group(1))
                if n <= 40:
                    return f"{n}+ years" if kind == "plus" else f"{n} years"
    if FRESHER_RE.search(t):
        return "Fresher / entry level"
    return ""


# ---------------- Genpact description trim ----------------
# Genpact description = "Job Description" paragraph + "Key Responsibilities" bullets.
# Namakku "Job Description" paragraph mattum venum; "Key Responsibilities" modhal-la irundhu vettidum.
DESC_HEADING = re.compile(r"^(job description|role description)\b\s*:?\s*(.*)$", re.I)
RESP_START = re.compile(r"^(key responsibilities|responsibilities|roles? (and|&) responsibilities)", re.I)


def trim_genpact_description(raw):
    lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip()]
    for i, ln in enumerate(lines):                 # "Job Description" heading irundha adhukku pinnaadi irundhu
        m = DESC_HEADING.match(ln)
        if m:
            first = m.group(2).strip()
            lines = ([first] if first else []) + lines[i + 1:]
            break
    cut = next((i for i, ln in enumerate(lines) if RESP_START.match(ln)), None)
    if cut:                                        # cut > 0 na mattum (munnaadi description text irukkanum)
        lines = lines[:cut]
    return "\n".join(lines)


# ---------------- Normalizers ----------------
def add_experience(row):
    text = " ".join([row["description"], row["qualification"], row["skills"]])
    row["experience"] = extract_experience(text)
    return row


def from_genpact(r):
    link = pick(r, "job_link", "Job Link").strip()
    raw_desc = pick(r, "job_description", "Job Description")
    qualification = QUAL_HEAD.sub("", clean_text(pick(r, "qualifications", "Qualification")))
    skills = clean_text(pick(r, "required_skills", "Skills"))
    row = {
        "source": "Genpact",
        "job_id": genpact_job_id(link),
        "job_name": clean_text(pick(r, "job_name", "Job Name")),
        "location": norm_location(pick(r, "location", "Job Location")),
        "posted_date": parse_date(pick(r, "posted_date", "Posted Day")),
        "skills": skills,
        "qualification": qualification,
        "description": clean_text(trim_genpact_description(raw_desc)),
        "job_link": link,
    }
    # Experience-ai muzhu text-la (Key Responsibilities-um sernthu) thedum; description mattum chinnadhaa irukkum
    row["experience"] = extract_experience(" ".join([clean_text(raw_desc), qualification, skills]))
    return row


def from_ey(r):
    return add_experience({
        "source": "EY",
        "job_id": clean_text(pick(r, "Job ID", "job_id")),
        "job_name": clean_text(pick(r, "Job Name", "job_name")),
        "location": norm_location(pick(r, "Job Location", "location")),
        "posted_date": parse_date(pick(r, "Posted Day", "posted_date")),
        "skills": clean_text(pick(r, "Skills")),
        "qualification": clean_text(pick(r, "Qualification", "qualifications")),
        "description": clean_text(pick(r, "Job Description", "job_description")),
        "job_link": pick(r, "Job Link", "job_link").strip(),
    })


# ---------------- Merge steps ----------------
def dedupe(rows):
    seen, out = set(), []
    for r in rows:
        key = (r["source"], r["job_id"] or r["job_link"])
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def within_window(rows):
    if not LAST_N_DAYS:
        return rows
    cutoff = (date.today() - timedelta(days=LAST_N_DAYS)).isoformat()
    return [r for r in rows if (r["posted_date"] >= cutoff if r["posted_date"] else KEEP_UNDATED)]


def group_ey_cities(rows):
    groups, out = {}, []
    for r in rows:
        if r["source"] != "EY":
            out.append(r)
            continue
        key = (r["job_name"], r["skills"], r["qualification"], r["description"])
        if key in groups:
            g = groups[key]
            for loc in r["location"].split("; "):
                if loc and loc not in g["location"].split("; "):
                    g["location"] += "; " + loc
        else:
            groups[key] = dict(r)
            out.append(groups[key])
    return out


# ---------------- SQL save ----------------
def save_to_sql(rows):
    """rows-ai SQLite table-la save pannum. (source, job_id) same na update, illa na pudhusaa serum."""
    cols = [c for c in FINAL_FIELDS]
    con = sqlite3.connect(DB_FILE)
    try:
        cur = con.cursor()
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS {DB_TABLE} (
                source        TEXT NOT NULL,
                job_id        TEXT NOT NULL,
                job_name      TEXT,
                location      TEXT,
                posted_date   TEXT,
                experience    TEXT,
                skills        TEXT,
                qualification TEXT,
                description   TEXT,
                job_link      TEXT,
                PRIMARY KEY (source, job_id)
            )""")
        cur.execute(f"CREATE INDEX IF NOT EXISTS idx_{DB_TABLE}_posted ON {DB_TABLE}(posted_date)")
        cur.execute(f"CREATE INDEX IF NOT EXISTS idx_{DB_TABLE}_location ON {DB_TABLE}(location)")

        data = []
        for r in rows:
            vals = {c: (r.get(c) or "") for c in cols}
            if not vals["job_id"]:                 # job_id illa na link-ai key-aa use pannum
                vals["job_id"] = vals["job_link"]
            if vals["job_id"]:
                data.append(tuple(vals[c] for c in cols))

        before = cur.execute(f"SELECT COUNT(*) FROM {DB_TABLE}").fetchone()[0]
        cur.executemany(
            f"""INSERT INTO {DB_TABLE} ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})
                ON CONFLICT(source, job_id) DO UPDATE SET
                {", ".join(f"{c}=excluded.{c}" for c in cols if c not in ("source", "job_id"))}""",
            data)
        con.commit()
        after = cur.execute(f"SELECT COUNT(*) FROM {DB_TABLE}").fetchone()[0]
        return len(data), after - before, after
    finally:
        con.close()


def main():
    print("Reading files...")
    gen = [from_genpact(r) for r in read_csv(GENPACT_FILE)]
    ey = [from_ey(r) for r in read_csv(EY_FILE)]
    print(f"  Genpact: {len(gen)} rows | EY: {len(ey)} rows")

    rows = dedupe(gen + ey)
    after_dedupe = len(rows)
    rows = within_window(rows)
    if GROUP_EY_CITIES:
        rows = group_ey_cities(rows)

    rows.sort(key=lambda r: r["posted_date"], reverse=True)

    try:
        with open(OUTPUT_FILE, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=FINAL_FIELDS)
            w.writeheader()
            w.writerows(rows)
    except PermissionError:
        sys.exit(f"'{OUTPUT_FILE}' vera app-la (Excel/WPS) open-la irukku. Close pannitu thirumba run pannunga.")

    print(f"\nCSV save aachu: {len(rows)} jobs -> {OUTPUT_FILE}")
    if SAVE_TO_SQL:
        try:
            sent, new, total = save_to_sql(rows)
            print(f"SQL save aachu: {DB_FILE} (table '{DB_TABLE}') | anuppinadhu: {sent} | pudhusaa sernthadhu: {new} | mothham: {total}")
        except sqlite3.Error as e:
            print(f"SQL save aagala ({e}). CSV save aachu. '{DB_FILE}' vera program-la lock-la irukkalaam.")

    print(f"  duplicates neekkina pin: {after_dedupe} | date window (last {LAST_N_DAYS} days) pin: {len(rows)}")
    for src in ("Genpact", "EY"):
        sub = [r for r in rows if r["source"] == src]
        print(f"  {src}: {len(sub)} jobs | skills illa: {sum(not r['skills'] for r in sub)} "
              f"| qualification illa: {sum(not r['qualification'] for r in sub)} "
              f"| experience kandupidichadhu: {sum(bool(r['experience']) for r in sub)}")


if __name__ == "__main__":
    main()