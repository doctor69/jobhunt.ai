#!/usr/bin/env python3
from __future__ import annotations
"""
Job scanner: fetches jobs from free job boards and company career pages,
scores them against the candidate profile in config/config.json, and writes
the results to data/jobs.json (plus a run summary in data/scan_meta.json).
Runs every 6 hours via GitHub Actions.

Scoring (max 100), all weights live in config.json:
  Role gate     : the title must read as a software engineering role the
                  candidate targets (backend / Java / full stack / platform /
                  staff ...) and must not hit an excluded term (junior,
                  manager, frontend-only, other-stack titles ...). Fail -> 0.
  Location gate : US-eligible remote, or within the local commute area.
                  Jobs restricted to other countries -> 0.
  Base          : +25 for passing both gates
  Skills        : weighted skill matches (Java, Spring Boot, Kafka ...),
                  capped at skills_cap
  Seniority     : +10 for senior / staff / lead / principal titles
  Location      : +20 remote (US-eligible)  |  +10 local hybrid/onsite
  Salary        : +10 / +7 / +4 by tier, -10 when the top of the range is low
"""

import concurrent.futures
import asyncio
import hashlib
import html as _html
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).parent.parent
DATA_DIR = ROOT / "data"
CONFIG_PATH = ROOT / "config" / "config.json"
JOBS_PATH = DATA_DIR / "jobs.json"
META_PATH = DATA_DIR / "scan_meta.json"

DESC_LIMIT = 2500  # characters of plain-text description kept per job

# Statuses set by apply.py or by hand that the scanner must never drop or change
# (the last four are set from the dashboard's tracking buttons)
FINAL_STATUSES = {"applied", "rejected", "failed", "error", "skipped",
                  "interviewing", "offer", "not_interested", "closed"}


def _run_playwright(coro):
    """Run a Playwright coroutine in a dedicated thread with its own event loop."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}


def load_config():
    with open(CONFIG_PATH) as f:
        cfg = json.load(f)
    # Overlay credentials from environment so scan can log into sources
    cfg["jobot_email"] = os.environ.get("JOBOT_EMAIL", cfg.get("jobot_email", ""))
    cfg["jobot_password"] = os.environ.get("JOBOT_PASSWORD", cfg.get("jobot_password", ""))
    return cfg


def load_existing_jobs():
    if JOBS_PATH.exists():
        with open(JOBS_PATH) as f:
            jobs = json.load(f)
        return {j["id"]: j for j in jobs}
    return {}


def make_id(url: str, title: str, company: str) -> str:
    raw = f"{url}{title}{company}".lower()
    return hashlib.md5(raw.encode()).hexdigest()[:12]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Text helpers ─────────────────────────────────────────────────────────────

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def to_plain(text: str | None) -> str:
    """HTML (possibly entity-escaped, as Greenhouse sends it) -> plain text."""
    if not text:
        return ""
    s = _html.unescape(str(text))
    if "<" in s:
        s = re.sub(r"(?i)<\s*(br|/p|/li|/h\d|/div)\s*/?>", "\n", s)
        s = _TAG_RE.sub(" ", s)
        s = _html.unescape(s)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _has_term(text: str, term: str) -> bool:
    """Whole-word / whole-phrase match. Terms like '.net' or 'c++' are handled."""
    t = term.lower().strip()
    if not t:
        return False
    pat = re.escape(t)
    left = r"(?<![a-z0-9])" if t[0].isalnum() else ""
    right = r"(?![a-z0-9])" if t[-1].isalnum() else ""
    return re.search(left + pat + right, text) is not None


def _any_term(text: str, terms) -> str | None:
    for t in terms or []:
        if _has_term(text, t):
            return t
    return None


def parse_date(value) -> datetime | None:
    """Best-effort parse of the many date formats the boards use."""
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            v = float(value)
            if v > 1e12:  # milliseconds
                v /= 1000
            return datetime.fromtimestamp(v, tz=timezone.utc)
        s = str(value).strip()
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            from email.utils import parsedate_to_datetime
            d = parsedate_to_datetime(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d
    except Exception:
        return None


def _extract_salary(text: str) -> int | None:
    """Parse the first annual USD salary figure found in plain text."""
    patterns = [
        r'\$\s*(\d{2,3})\s*[kK]\b',                     # $120k
        r'\$\s*(\d{2,3}),\d{3}\b',                      # $120,000
        r'\b(\d{2,3})[kK]\s*[-–to]+\s*\$?(\d{2,3})[kK]', # 120K-150K
        r'USD\s+(\d{2,3})[kK]',                          # USD 120K
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            val = int(m.group(1))
            return val * 1000 if val < 500 else val
    return None


def _salary_num(v) -> int | None:
    try:
        if v in (None, "", 0, "0"):
            return None
        n = int(float(str(v).replace(",", "").replace("$", "")))
        if n < 1000:  # "150" meaning 150k
            n *= 1000
        # Ignore hourly / monthly numbers that slipped through
        return n if 30_000 <= n <= 1_000_000 else None
    except Exception:
        return None


# ── Scoring ──────────────────────────────────────────────────────────────────

DEFAULT_PROFILE = {
    "role_nouns": ["engineer", "developer", "architect", "programmer", "swe", "sde"],
    "role_qualifiers": [
        "software", "backend", "back end", "back-end", "java", "jvm", "spring",
        "full stack", "fullstack", "full-stack", "platform", "api", "apis",
        "microservices", "microservice", "application", "applications", "cloud",
        "server", "systems", "distributed", "integration", "integrations",
        "payments", "fintech", "staff", "principal", "senior", "lead", "sr",
    ],
    "title_exclude": [],
    "senior_terms": ["senior", "sr", "sr.", "staff", "lead", "principal", "iii", "iv"],
    "skills": {"java": 15},
    "skills_cap": 35,
    "us_terms": ["united states", "usa", "us", "u.s.", "america", "americas",
                 "north america", "anywhere", "worldwide", "global"],
    "non_us_terms": [],
    "local_terms": [],
    "remote_terms": ["remote", "anywhere", "work from home", "wfh", "distributed",
                     "worldwide"],
}


def _profile(config: dict) -> dict:
    p = dict(DEFAULT_PROFILE)
    p.update({k: v for k, v in (config.get("profile") or {}).items() if v is not None})
    return p


def classify_title(title: str, config: dict) -> tuple[bool, str]:
    """Return (passes, reason) for the role gate on a job title."""
    p = _profile(config)
    t = _norm(title)
    raw = (title or "").lower()
    if not t:
        return False, "empty title"
    bad = _any_term(raw, p["title_exclude"])
    if bad:
        return False, f"title excludes '{bad}'"
    if not _any_term(t, p["role_nouns"]):
        return False, "not an engineering title"
    if _any_term(raw, p["role_qualifiers"]) or _any_term(t, p["role_qualifiers"]):
        return True, ""
    # Bare titles like "Staff Engineer" or "Senior Developer II" are fine too
    rest = t
    for w in list(p["senior_terms"]) + list(p["role_nouns"]) + ["i", "ii", "iii", "iv", "v", "remote"]:
        rest = re.sub(rf"(?<![a-z0-9]){re.escape(_norm(w))}(?![a-z0-9])", " ", rest)
    if not rest.strip():
        return True, ""
    return False, "not a software role"


def classify_location(job: dict, config: dict) -> str:
    """
    'remote'  : remote and open to US-based candidates
    'local'   : on-site / hybrid inside the candidate's commute area
    'no'      : anything else
    """
    p = _profile(config)
    loc = (job.get("location") or "").lower()
    title = (job.get("title") or "").lower()
    remote_board = job.get("source") in set(config.get("remote_only_sources", []))
    # Boards that mostly list jobs abroad: only count a job when it names the US
    abroad_board = job.get("source") in set(config.get("non_us_sources", []))

    is_remote = bool(job.get("remote_flag")) or remote_board \
        or _any_term(loc, p["remote_terms"]) is not None \
        or _has_term(title, "remote")

    us_hit = _any_term(loc, p["us_terms"])
    non_us_hit = _any_term(loc, p["non_us_terms"])
    local_hit = _any_term(loc, p["local_terms"])

    if abroad_board and not us_hit:
        return "no"
    # Boards that list allowed countries (Himalayas): the US has to be one of them
    if job.get("country_restricted") and not us_hit:
        return "no"
    if is_remote:
        # A remote job explicitly limited to other countries is not usable
        if non_us_hit and not us_hit:
            return "no"
        return "remote"
    if local_hit and not non_us_hit:
        return "local"
    return "no"


def score_job(job: dict, config: dict) -> dict:
    """Score a job in place and return it. Score 0 means 'not a fit'."""
    p = _profile(config)
    title = job.get("title", "") or ""
    desc = to_plain(job.get("description", ""))
    text = " ".join([title, desc, job.get("tags", "") or ""]).lower()

    job["remote"] = False
    job["matched_keywords"] = []
    job["fit_reason"] = ""

    ok, why = classify_title(title, config)
    if not ok:
        job["score"] = 0
        job["fit_reason"] = why
        return job

    where = classify_location(job, config)
    job["work_mode"] = where
    if where == "no":
        job["score"] = 0
        job["fit_reason"] = "location not US-remote or local"
        return job
    job["remote"] = where == "remote"

    score = 25

    # Skills
    matched, pts = [], 0
    for skill, weight in (p.get("skills") or {}).items():
        if _has_term(text, skill):
            matched.append(skill)
            pts += int(weight)
    score += min(pts, int(p.get("skills_cap", 35)))
    job["matched_keywords"] = matched

    # Seniority
    if _any_term(title.lower(), p["senior_terms"]):
        score += 10

    # Adjacent roles and stacks are listed, just ranked below the core fit
    penalties = []
    for term, pen in (p.get("title_penalties") or {}).items():
        if _has_term(title.lower(), term):
            score += int(pen)
            penalties.append(term)
    job["penalized_for"] = penalties

    # Contract / freelance (title, location or tags only; descriptions mention
    # "contract" for many unrelated reasons)
    head = " ".join([title, job.get("location", "") or "", job.get("tags", "") or ""]).lower()
    job["work_type"] = "contract" if _any_term(head, p.get("contract_terms") or []) else "full-time"

    # Location
    score += 20 if where == "remote" else 10

    # Salary (annual USD)
    sal_min = _salary_num(job.get("salary_min"))
    sal_max = _salary_num(job.get("salary_max"))
    sal = sal_min or sal_max or _extract_salary(text)
    if sal:
        if sal >= 150_000:   score += 10
        elif sal >= 130_000: score += 7
        elif sal >= 110_000: score += 4
        top = sal_max or sal
        if top < config.get("min_salary_floor", 90_000):
            score -= 10
    job["salary_parsed"] = sal

    job["score"] = max(0, min(score, 100))
    return job


_SALARY_RANGE_RE = re.compile(r"\$\s*([\d,]+)\s*(?:[-–]|to)\s*\$\s*([\d,]+)")


def clean_jobot(job: dict) -> dict:
    """
    Jobot's search cards come back as one text blob:
    "Senior Java Developer\n$140,000 - $170,000Tampa, FL Remote".
    Split it into title, salary and location so scoring sees the real values.
    """
    if job.get("source") != "jobot":
        return job
    raw = job.get("title") or ""
    lines = [x.strip() for x in raw.splitlines() if x.strip()]
    if len(lines) <= 1 and "$" not in raw:
        return job
    title = lines[0] if lines else raw
    rest = " ".join(lines[1:])
    if "$" in title:  # salary glued onto the title line
        title, _, tail = title.partition("$")
        rest = "$" + tail + " " + rest
    job["title"] = title.strip(" -|")
    m = _SALARY_RANGE_RE.search(rest)
    if m:
        job["salary_min"] = _salary_num(m.group(1))
        job["salary_max"] = _salary_num(m.group(2))
        rest = rest[m.end():]
    rest = rest.strip()
    if rest:
        job["location"] = rest
        job["remote_flag"] = bool(re.search(r"(?i)\bremote\b", rest + " " + raw))
    elif re.search(r"(?i)\bremote\b", raw):
        job["remote_flag"] = True
    return job


def finalize(job: dict) -> dict:
    """Normalize a freshly fetched job: plain-text description, timestamps."""
    clean_jobot(job)
    job["description"] = to_plain(job.get("description"))[:DESC_LIMIT]
    job["title"] = (job.get("title") or "").strip()
    job["company"] = (job.get("company") or "").strip() or "Unknown"
    job.setdefault("tags", "")
    job.setdefault("salary_min", None)
    job.setdefault("salary_max", None)
    job.setdefault("posted_at", "")
    job.setdefault("status", "new")
    job.setdefault("found_at", now_iso())
    return job


def _job(src: str, url: str, title: str, company: str, **kw) -> dict:
    j = {
        "id": make_id(url, title, company),
        "title": title or "",
        "company": company or "",
        "url": url or "",
        "source": src,
        "status": "new",
        "found_at": now_iso(),
    }
    j.update(kw)
    return j


def _get(url: str, **kw):
    kw.setdefault("headers", HEADERS)
    kw.setdefault("timeout", 25)
    r = requests.get(url, **kw)
    r.raise_for_status()
    return r


# ── Sources ──────────────────────────────────────────────────────────────────

def fetch_remotive(config: dict) -> list[dict]:
    """Remotive asks callers to keep requests rare, so one call per category."""
    jobs = []
    for cat in config.get("remotive_categories", ["software-dev"]):
        try:
            r = _get("https://remotive.com/api/remote-jobs", params={"category": cat})
            for j in r.json().get("jobs", []):
                jobs.append(_job(
                    "remotive", j["url"], j["title"], j["company_name"],
                    location=j.get("candidate_required_location") or "Remote",
                    description=j.get("description") or "",
                    tags=" ".join(j.get("tags") or []),
                    salary_min=j.get("salary_min"), salary_max=j.get("salary_max"),
                    posted_at=j.get("publication_date", ""),
                    remote_flag=True,
                ))
        except Exception as e:
            print(f"[remotive/{cat}] {e}", file=sys.stderr)
    return jobs


def fetch_remoteok(config: dict) -> list[dict]:
    jobs = []
    try:
        r = _get("https://remoteok.com/api")
        for j in r.json():
            if not isinstance(j, dict) or not j.get("position"):
                continue  # first element is the API notice
            url = j.get("url") or f"https://remoteok.com/remote-jobs/{j.get('id', '')}"
            jobs.append(_job(
                "remoteok", url, j.get("position", ""), j.get("company", ""),
                location=j.get("location") or "Remote",
                description=j.get("description") or "",
                tags=" ".join(j.get("tags") or []),
                salary_min=j.get("salary_min"), salary_max=j.get("salary_max"),
                posted_at=j.get("date") or j.get("epoch", ""),
                remote_flag=True,
            ))
    except Exception as e:
        print(f"[remoteok] {e}", file=sys.stderr)
    return jobs


def fetch_jobicy(config: dict) -> list[dict]:
    jobs = []
    for tag in config.get("jobicy_tags", ["java"]):
        try:
            r = _get("https://jobicy.com/api/v2/remote-jobs",
                     params={"count": 50, "geo": "usa", "tag": tag})
            for j in r.json().get("jobs", []):
                jobs.append(_job(
                    "jobicy", j.get("url", ""), j.get("jobTitle", ""), j.get("companyName", ""),
                    location=j.get("jobGeo") or "USA",
                    description=j.get("jobDescription") or j.get("jobExcerpt") or "",
                    tags=" ".join(j.get("jobIndustry") or []) if isinstance(j.get("jobIndustry"), list) else str(j.get("jobIndustry") or ""),
                    salary_min=j.get("annualSalaryMin"), salary_max=j.get("annualSalaryMax"),
                    posted_at=j.get("pubDate", ""),
                    remote_flag=True,
                ))
        except Exception as e:
            print(f"[jobicy/{tag}] {e}", file=sys.stderr)
    return jobs


def fetch_himalayas(config: dict) -> list[dict]:
    jobs = []
    for q in config.get("himalayas_queries", ["java"]):
        try:
            r = _get("https://himalayas.app/jobs/api/search", params={"q": q})
            for j in r.json().get("jobs", []):
                restr = j.get("locationRestrictions") or []
                if isinstance(restr, list):
                    restr = ", ".join(x if isinstance(x, str) else str(x.get("name", "")) for x in restr)
                url = j.get("applicationLink") or j.get("guid") or ""
                jobs.append(_job(
                    "himalayas", url, j.get("title", ""), j.get("companyName", ""),
                    location=f"Remote ({restr})" if restr else "Remote (Worldwide)",
                    country_restricted=bool(restr),
                    description=j.get("description") or j.get("excerpt") or "",
                    tags=" ".join(j.get("categories") or []) if isinstance(j.get("categories"), list) else "",
                    salary_min=j.get("minSalary"), salary_max=j.get("maxSalary"),
                    posted_at=j.get("pubDate", ""),
                    remote_flag=True,
                ))
        except Exception as e:
            print(f"[himalayas/{q}] {e}", file=sys.stderr)
    return jobs


def fetch_weworkremotely(config: dict) -> list[dict]:
    from bs4 import BeautifulSoup
    jobs = []
    for cat in config.get("wwr_categories", ["remote-back-end-programming-jobs"]):
        try:
            r = _get(f"https://weworkremotely.com/categories/{cat}.rss")
            soup = BeautifulSoup(r.content, "xml")
            for it in soup.find_all("item"):
                raw_title = (it.title.get_text(strip=True) if it.title else "")
                company, _, title = raw_title.partition(":")
                if not title:
                    company, title = "", raw_title
                region = it.find("region")
                link = it.link.get_text(strip=True) if it.link else ""
                jobs.append(_job(
                    "weworkremotely", link, title.strip(), company.strip(),
                    location=f"Remote ({region.get_text(strip=True)})" if region else "Remote",
                    description=it.description.get_text() if it.description else "",
                    posted_at=it.pubDate.get_text(strip=True) if it.pubDate else "",
                    remote_flag=True,
                ))
        except Exception as e:
            print(f"[weworkremotely/{cat}] {e}", file=sys.stderr)
    return jobs


def fetch_greenhouse(config: dict) -> list[dict]:
    """Company career boards hosted on Greenhouse (public job-board API)."""
    jobs = []
    for board in config.get("greenhouse_boards", []):
        try:
            r = _get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs",
                     params={"content": "true"}, timeout=40)
            data = r.json()
            for j in data.get("jobs", []):
                # Skip early on title so we don't carry thousands of postings
                if not classify_title(j.get("title", ""), config)[0]:
                    continue
                company = j.get("company_name") or board.replace("-", " ").title()
                jobs.append(_job(
                    "greenhouse", j.get("absolute_url", ""), j.get("title", ""), company,
                    location=(j.get("location") or {}).get("name", ""),
                    description=j.get("content") or "",
                    posted_at=j.get("first_published") or j.get("updated_at", ""),
                ))
        except Exception as e:
            print(f"[greenhouse/{board}] {e}", file=sys.stderr)
    return jobs


def fetch_lever(config: dict) -> list[dict]:
    """Company career boards hosted on Lever (public postings API)."""
    jobs = []
    for co in config.get("lever_boards", []):
        try:
            r = _get(f"https://api.lever.co/v0/postings/{co}", params={"mode": "json"}, timeout=40)
            for j in r.json():
                if not classify_title(j.get("text", ""), config)[0]:
                    continue
                cats = j.get("categories") or {}
                locs = cats.get("allLocations") or [cats.get("location") or ""]
                sr = j.get("salaryRange") or {}
                jobs.append(_job(
                    "lever", j.get("hostedUrl", ""), j.get("text", ""), co.replace("-", " ").title(),
                    location=", ".join(x for x in locs if x),
                    description=j.get("descriptionPlain") or j.get("description") or "",
                    salary_min=sr.get("min"), salary_max=sr.get("max"),
                    posted_at=j.get("createdAt", ""),
                    remote_flag=(j.get("workplaceType") == "remote"),
                ))
        except Exception as e:
            print(f"[lever/{co}] {e}", file=sys.stderr)
    return jobs


def fetch_hackernews(config: dict) -> list[dict]:
    """Remote posts from the latest Hacker News 'Who is hiring?' thread."""
    jobs = []
    try:
        r = _get("https://hn.algolia.com/api/v1/search_by_date",
                 params={"tags": "story,author_whoishiring", "hitsPerPage": 10})
        story = next((h for h in r.json().get("hits", [])
                      if (h.get("title") or "").lower().startswith("ask hn: who is hiring")), None)
        if not story:
            print("[hackernews] no 'Who is hiring?' thread found", file=sys.stderr)
            return jobs
        item = _get(f"https://hn.algolia.com/api/v1/items/{story['objectID']}", timeout=60).json()
        for c in item.get("children") or []:
            text = to_plain(re.sub(r"(?i)<p>", "\n", c.get("text") or ""))
            if not text:
                continue
            header = text.split("\n", 1)[0][:300]
            if not re.search(r"(?i)\bremote\b", header):
                continue
            parts = [x.strip() for x in header.split("|") if x.strip()]
            if len(parts) < 2:
                continue
            company = parts[0][:80]
            role = next((x for x in parts[1:] if classify_title(x, config)[0]), None)
            if not role:
                continue
            where = " | ".join(x for x in parts[1:] if x is not role)
            jobs.append(_job(
                "hackernews", f"https://news.ycombinator.com/item?id={c.get('id')}",
                role[:140], company,
                location=where[:160] or "Remote",
                description=text,
                posted_at=c.get("created_at", ""),
                remote_flag=True,
            ))
    except Exception as e:
        print(f"[hackernews] {e}", file=sys.stderr)
    return jobs


def fetch_workingnomads(config: dict) -> list[dict]:
    jobs = []
    try:
        r = _get("https://www.workingnomads.com/api/exposed_jobs/", timeout=40)
        for j in r.json():
            if (j.get("category_name") or "").lower() not in ("development", "devops", "system administration", ""):
                continue
            jobs.append(_job(
                "workingnomads", j.get("url", ""), j.get("title", ""), j.get("company_name", ""),
                location=j.get("location") or "Remote",
                description=j.get("description") or "",
                tags=j.get("tags") if isinstance(j.get("tags"), str) else " ".join(j.get("tags") or []),
                posted_at=j.get("pub_date", ""),
                remote_flag=True,
            ))
    except Exception as e:
        print(f"[workingnomads] {e}", file=sys.stderr)
    return jobs


def fetch_ashby(config: dict) -> list[dict]:
    """Company career boards hosted on Ashby (public posting API)."""
    jobs = []
    for org in config.get("ashby_boards", []):
        try:
            r = _get(f"https://api.ashbyhq.com/posting-api/job-board/{org}",
                     params={"includeCompensation": "true"}, timeout=40)
            for j in r.json().get("jobs", []):
                if j.get("isListed") is False or not classify_title(j.get("title", ""), config)[0]:
                    continue
                locs = [j.get("location") or ""] + [
                    (x.get("location") if isinstance(x, dict) else str(x))
                    for x in (j.get("secondaryLocations") or [])]
                comp = (j.get("compensation") or {}).get("compensationTierSummary") or ""
                remote = bool(j.get("isRemote")) or (j.get("workplaceType") or "").lower() == "remote"
                jobs.append(_job(
                    "ashby", j.get("jobUrl") or j.get("applyUrl", ""), j.get("title", ""),
                    org.replace("-", " ").title(),
                    location=", ".join(x for x in locs if x) + (" (Remote)" if remote else ""),
                    description=(j.get("descriptionPlain") or j.get("descriptionHtml") or "") + ("\n" + comp if comp else ""),
                    salary_min=_extract_salary(comp) if comp else None,
                    posted_at=j.get("publishedAt", ""),
                    remote_flag=remote,
                ))
        except Exception as e:
            print(f"[ashby/{org}] {e}", file=sys.stderr)
    return jobs


# ── Older sources (kept selectable from config.json "sources") ────────────────

def fetch_arbeitnow(config: dict) -> list[dict]:
    jobs = []
    try:
        r = requests.get(
            "https://www.arbeitnow.com/api/job-board-api",
            headers=HEADERS,
            timeout=20,
        )
        r.raise_for_status()
        for j in r.json().get("data", []):
            jobs.append({
                "id": make_id(j["url"], j["title"], j["company_name"]),
                "title": j["title"],
                "company": j["company_name"],
                "location": j.get("location", "Remote"),
                "url": j["url"],
                "description": (j.get("description") or "")[:3000],
                "tags": " ".join(j.get("tags") or []),
                "salary_min": None,
                "salary_max": None,
                "posted_at": str(j.get("created_at", "")),
                "source": "arbeitnow",
                "status": "new",
                "found_at": datetime.now(timezone.utc).isoformat(),
            })
    except Exception as e:
        print(f"[arbeitnow] {e}", file=sys.stderr)
    return jobs


def fetch_themuse(config: dict) -> list[dict]:
    jobs = []
    try:
        categories = config.get("muse_categories", ["Engineering"])
        for cat in categories:
            r = requests.get(
                "https://www.themuse.com/api/public/jobs",
                params={"category": cat, "page": 1, "descending": "true"},
                headers=HEADERS,
                timeout=20,
            )
            r.raise_for_status()
            for j in r.json().get("results", []):
                loc = (j.get("locations") or [{}])[0].get("name", "Remote")
                url = j.get("refs", {}).get("landing_page", "")
                jobs.append({
                    "id": make_id(url, j["name"], j["company"]["name"]),
                    "title": j["name"],
                    "company": j["company"]["name"],
                    "location": loc,
                    "url": url,
                    "description": (j.get("contents") or "")[:3000],
                    "tags": " ".join(c["name"] for c in j.get("categories") or []),
                    "salary_min": None,
                    "salary_max": None,
                    "posted_at": j.get("publication_date", ""),
                    "source": "themuse",
                    "status": "new",
                    "found_at": datetime.now(timezone.utc).isoformat(),
                })
    except Exception as e:
        print(f"[themuse] {e}", file=sys.stderr)
    return jobs


# ── Dice ─────────────────────────────────────────────────────────────────────

def fetch_dice(config: dict) -> list[dict]:
    jobs = []
    keywords = config.get("keywords", [])
    query = " ".join(keywords[:4]) if keywords else "software engineer"
    try:
        r = requests.get(
            "https://job-search-api.svc.dhigroupinc.com/v1/dice/jobs/search",
            params={
                "q": query,
                "countryCode": "US",
                "radius": 30,
                "radiusUnit": "mi",
                "page": 1,
                "pageSize": 50,
                "language": "en",
            },
            headers={**HEADERS, "accept": "application/json"},
            timeout=20,
        )
        r.raise_for_status()
        for j in r.json().get("data", []):
            url = j.get("detailUrl") or j.get("applyUrl") or ""
            if not url.startswith("http"):
                url = f"https://www.dice.com/jobs/detail/{j.get('id', '')}"
            jobs.append({
                "id": make_id(url, j.get("title", ""), j.get("company", "")),
                "title": j.get("title", ""),
                "company": j.get("company", ""),
                "location": j.get("location", "Remote"),
                "url": url,
                "description": (j.get("jobDescription") or "")[:3000],
                "tags": " ".join(j.get("skills") or []),
                "salary_min": None,
                "salary_max": None,
                "posted_at": j.get("postedDate", ""),
                "source": "dice",
                "status": "new",
                "found_at": datetime.now(timezone.utc).isoformat(),
            })
    except Exception as e:
        print(f"[dice] {e}", file=sys.stderr)
    return jobs


# ── ZipRecruiter ──────────────────────────────────────────────────────────────

def fetch_ziprecruiter(config: dict) -> list[dict]:
    """Scrape ZipRecruiter search results (HTML, no API key needed)."""
    from bs4 import BeautifulSoup
    jobs = []
    keywords = config.get("keywords", [])
    query = "+".join(keywords[:3]) if keywords else "software+engineer"
    location = config.get("location", "Remote")
    try:
        url = (
            f"https://www.ziprecruiter.com/candidate/search"
            f"?search={query}&location={location}&days=7"
        )
        r = requests.get(url, headers=HEADERS, timeout=25)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "lxml")

        for article in soup.select("article.job_result, div[data-job-id]"):
            title_el = article.select_one("h2 a, .job_title a, a[data-job-title]")
            co_el = article.select_one(".hiring_company_text, a.hiring_company, .company_name")
            loc_el = article.select_one(".location, .job_location")
            desc_el = article.select_one(".job_description, p.job_snippet")
            link_el = article.select_one("a[href*='/jobs/'], a[data-job-url]")

            title = title_el.get_text(strip=True) if title_el else ""
            company = co_el.get_text(strip=True) if co_el else ""
            href = link_el["href"] if link_el and link_el.get("href") else ""
            if not href.startswith("http"):
                href = "https://www.ziprecruiter.com" + href

            if not title or not href:
                continue

            jobs.append({
                "id": make_id(href, title, company),
                "title": title,
                "company": company,
                "location": loc_el.get_text(strip=True) if loc_el else location,
                "url": href,
                "description": desc_el.get_text(strip=True) if desc_el else "",
                "tags": "",
                "salary_min": None,
                "salary_max": None,
                "posted_at": "",
                "source": "ziprecruiter",
                "status": "new",
                "found_at": datetime.now(timezone.utc).isoformat(),
            })
    except Exception as e:
        print(f"[ziprecruiter] {e}", file=sys.stderr)
    return jobs


# ── Robert Half ───────────────────────────────────────────────────────────────

def fetch_roberthalf(config: dict) -> list[dict]:
    from bs4 import BeautifulSoup
    jobs = []
    keywords = config.get("keywords", [])
    query = " ".join(keywords[:3]) if keywords else "software engineer"
    try:
        r = requests.get(
            "https://www.roberthalf.com/us/en/jobs",
            params={"keywords": query, "location": "remote", "industry": "Technology"},
            headers={**HEADERS, "accept": "application/json, text/html"},
            timeout=25,
        )
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "lxml")

        for card in soup.select("div.job-card, article.job-listing, li.job-result"):
            title_el = card.select_one("h2, h3, .job-title, a.title")
            co_el = card.select_one(".company, .employer")
            loc_el = card.select_one(".location, .job-location")
            link_el = card.select_one("a[href*='/job/'], a[href*='/jobs/']")
            desc_el = card.select_one(".description, p")

            title = title_el.get_text(strip=True) if title_el else ""
            href = link_el["href"] if link_el and link_el.get("href") else ""
            if not href.startswith("http"):
                href = "https://www.roberthalf.com" + href
            if not title or not href:
                continue

            jobs.append({
                "id": make_id(href, title, co_el.get_text(strip=True) if co_el else ""),
                "title": title,
                "company": co_el.get_text(strip=True) if co_el else "Robert Half",
                "location": loc_el.get_text(strip=True) if loc_el else "Remote",
                "url": href,
                "description": desc_el.get_text(strip=True) if desc_el else "",
                "tags": "",
                "salary_min": None,
                "salary_max": None,
                "posted_at": "",
                "source": "roberthalf",
                "status": "new",
                "found_at": datetime.now(timezone.utc).isoformat(),
            })
    except Exception as e:
        print(f"[roberthalf] {e}", file=sys.stderr)
    return jobs



# ── Jobot ─────────────────────────────────────────────────────────────────────

def fetch_jobot(config: dict) -> list[dict]:
    """
    Fetch Jobot job listings via Playwright.
    Logs in with credentials when available so authenticated job listings
    (including salary data and Easy Apply jobs) are visible.
    Falls back to unauthenticated search if login fails or credentials are absent.
    """
    try:
        return _run_playwright(_fetch_jobot_playwright(config))
    except Exception as e:
        print(f"[jobot] Playwright fetch failed: {e}", file=sys.stderr)
        return []


async def _fetch_jobot_playwright(config: dict, headless: bool = True, slow_mo: int = 0) -> list[dict]:
    from playwright.async_api import async_playwright

    jobs = []
    keywords = config.get("keywords", [])
    query = " ".join(keywords[:4]) if keywords else "software engineer"
    email = config.get("jobot_email", "")
    password = config.get("jobot_password", "")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=headless,
            slow_mo=slow_mo,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        ctx = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            )
        )
        page = await ctx.new_page()

        # ── Login (two-step: email → password) ───────────────────────────────
        if email and password:
            try:
                await page.goto(
                    "https://jobot.com/login/email-sign-in",
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                # Step 1: email
                await page.wait_for_selector("input[type='email']", timeout=8000)
                await page.locator("input[type='email']").first.click()
                await page.locator("input[type='email']").first.type(email, delay=30)
                submitted = False
                for sel in [
                    "button[type='submit']", "button:has-text('Sign in')",
                    "button:has-text('Sign In')", "button:has-text('Continue')",
                ]:
                    try:
                        await page.locator(sel).first.click(timeout=2000)
                        submitted = True
                        break
                    except Exception:
                        continue
                if not submitted:
                    await page.keyboard.press("Enter")

                # Step 2: password
                await page.wait_for_selector("input[type='password']", timeout=10000)
                await page.locator("input[type='password']").first.click()
                await page.locator("input[type='password']").first.type(password, delay=30)
                submitted = False
                for sel in [
                    "button[type='submit']", "button:has-text('Sign In')",
                    "button:has-text('Sign in')", "button:has-text('Log in')",
                ]:
                    try:
                        await page.locator(sel).first.click(timeout=2000)
                        submitted = True
                        break
                    except Exception:
                        continue
                if not submitted:
                    await page.keyboard.press("Enter")

                await asyncio.sleep(4)
                print(f"[jobot] Logged in — URL: {page.url}", file=sys.stderr)
            except Exception as e:
                print(f"[jobot] Login failed (continuing unauthenticated): {e}", file=sys.stderr)

        # ── Search (one pass per query) ─────────────────────────────────────
        queries = config.get("jobot_queries") or [config.get("jobot_query", "java developer")]
        seen_ids: set[str] = set()
        for q in queries:
            # Use a short, clean query — Jobot fails to match long keyword strings
            short_query = q.replace(" ", "+")
            try:
                search_url = f"https://jobot.com/search?q={short_query}&l=Remote"
                await page.goto(search_url, wait_until="domcontentloaded", timeout=30000)

                # Jobot renders job cards as links with &j=<id> in the search URL.
                # Wait for those to appear (populated by a client-side API call).
                print(f"[jobot] Waiting for job results to load…", file=sys.stderr)
                try:
                    await page.wait_for_selector("a[href*='&j=']", timeout=15000)
                except Exception:
                    print(f"[jobot] Timed out — page: {page.url}", file=sys.stderr)

                await asyncio.sleep(1)

                # Scrape all job-card links (?…&j=<id>)
                from urllib.parse import urlparse, parse_qs
                links = await page.locator("a[href*='&j=']").all()

                for link in links:
                    try:
                        href = (await link.get_attribute("href") or "").strip()
                        if not href:
                            continue
                        full_href = f"https://jobot.com{href}" if href.startswith("/") else href

                        # Extract job id from the j= param
                        qs = parse_qs(urlparse(full_href).query)
                        jid = (qs.get("j") or [""])[0]
                        if not jid or jid in seen_ids:
                            continue
                        seen_ids.add(jid)

                        # Title comes from the link text or nearest heading in its card
                        title = (await link.inner_text()).strip()
                        if not title or len(title) < 3:
                            for h_sel in ["h1", "h2", "h3", "h4"]:
                                h_el = link.locator(f"xpath=ancestor::*[1]//{h_sel}")
                                if await h_el.count():
                                    title = (await h_el.first.inner_text()).strip()
                                    break

                        # Company / location from sibling elements inside the card
                        card = link.locator(
                            "xpath=ancestor::*["
                            "contains(@class,'card') or contains(@class,'job') or "
                            "contains(@class,'item') or contains(@class,'result') or "
                            "contains(@class,'listing')][1]"
                        )
                        company, location = "Unknown", "Remote"
                        if await card.count():
                            for co_sel in ["[class*='company']", "[class*='employer']", "span", "p"]:
                                el = card.locator(co_sel)
                                if await el.count():
                                    txt = (await el.first.inner_text()).strip()
                                    if txt and txt != title and len(txt) < 80:
                                        company = txt
                                        break
                            for loc_sel in ["[class*='location']", "[class*='city']", "[class*='remote']"]:
                                el = card.locator(loc_sel)
                                if await el.count():
                                    location = (await el.first.inner_text()).strip()
                                    break

                        if not title:
                            continue

                        jobs.append({
                            "id": f"jobot_{jid}",
                            "title": title,
                            "company": company,
                            "location": location,
                            "description": "",
                            "url": full_href,
                            "tags": "",
                            "salary_min": None,
                            "salary_max": None,
                            "posted_at": "",
                            "source": "jobot",
                            "status": "new",
                            "found_at": datetime.now(timezone.utc).isoformat(),
                        })
                    except Exception:
                        continue

                print(f"[jobot] {len(jobs)} jobs found", file=sys.stderr)

            except Exception as e:
                print(f"[jobot] Search failed: {e}", file=sys.stderr)

        await browser.close()

    return jobs


# ── Main ─────────────────────────────────────────────────────────────────────

SOURCE_MAP = {
    "remotive": fetch_remotive,
    "remoteok": fetch_remoteok,
    "jobicy": fetch_jobicy,
    "himalayas": fetch_himalayas,
    "weworkremotely": fetch_weworkremotely,
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
    "hackernews": fetch_hackernews,
    "workingnomads": fetch_workingnomads,
    "jobot": fetch_jobot,
    # Older sources, off by default (see README)
    "arbeitnow": fetch_arbeitnow,
    "themuse": fetch_themuse,
    "dice": fetch_dice,
    "ziprecruiter": fetch_ziprecruiter,
    "roberthalf": fetch_roberthalf,
}


def _dedupe_key(job: dict) -> str:
    return _norm(job.get("title", "")) + "|" + _norm(job.get("company", ""))


def _is_fresh(job: dict, cutoff: datetime) -> bool:
    posted = parse_date(job.get("posted_at"))
    if posted:
        return posted >= cutoff
    found = parse_date(job.get("found_at"))
    return found is None or found >= cutoff


def main():
    print("=== Job Scanner Starting ===")
    config = load_config()
    existing = load_existing_jobs()

    min_score = config.get("min_score", 55)
    auto_approve_score = config.get("auto_approve_score", 80)
    max_age_days = config.get("max_age_days", 21)
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)

    # ── Fetch every source in parallel ───────────────────────────────────────
    sources = [s for s in config.get("sources", list(SOURCE_MAP)) if s in SOURCE_MAP]
    for s in config.get("sources", []):
        if s not in SOURCE_MAP:
            print(f"[warn] Unknown source: {s}", file=sys.stderr)

    per_source: dict[str, dict] = {s: {"fetched": 0, "kept": 0} for s in sources}
    raw_jobs: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(SOURCE_MAP[s], config): s for s in sources}
        for fut in concurrent.futures.as_completed(futures):
            src = futures[fut]
            try:
                got = fut.result() or []
            except Exception as e:
                print(f"[{src}] failed: {e}", file=sys.stderr)
                got = []
            per_source[src]["fetched"] = len(got)
            print(f"Fetched {len(got):4d} from {src}")
            raw_jobs.extend(got)

    # ── Re-score what we already have with the current profile ──────────────
    # Keeps the list honest when config.json changes. Jobs the candidate has
    # acted on (applied / rejected / failed ...) are always kept as records.
    kept: dict[str, dict] = {}
    dropped_old = dropped_fit = 0
    for jid, j in existing.items():
        if j.get("status") in FINAL_STATUSES:
            kept[jid] = j
            continue
        if not _is_fresh(j, cutoff):
            dropped_old += 1
            continue
        j["description"] = to_plain(j.get("description"))[:DESC_LIMIT]
        clean_jobot(j)
        score_job(j, config)
        if j["score"] < min_score:
            dropped_fit += 1
            continue
        j["status"] = "approved" if j["score"] >= auto_approve_score else "new"
        kept[jid] = j

    seen_keys = {_dedupe_key(j) for j in kept.values()}

    # ── Add new jobs ─────────────────────────────────────────────────────────
    added = approved = 0
    for job in raw_jobs:
        job = finalize(job)
        if not job["url"] or not _is_fresh(job, cutoff):
            continue
        score_job(job, config)
        if job["score"] < min_score:
            continue
        if job["id"] in kept:
            prev = kept[job["id"]]
            if prev.get("status") not in FINAL_STATUSES:
                for k in ("score", "matched_keywords", "remote", "work_mode",
                          "salary_parsed", "fit_reason", "work_type", "penalized_for"):
                    prev[k] = job.get(k)
            continue
        key = _dedupe_key(job)
        if key in seen_keys:
            continue  # same role already listed from another board
        seen_keys.add(key)
        if job["score"] >= auto_approve_score:
            job["status"] = "approved"
            approved += 1
        kept[job["id"]] = job
        added += 1
        per_source.setdefault(job["source"], {"fetched": 0, "kept": 0})

    for j in kept.values():
        s = j.get("source")
        if s in per_source and j.get("status") not in FINAL_STATUSES:
            per_source[s]["kept"] += 1

    all_jobs = sorted(kept.values(), key=lambda j: (-j.get("score", 0), j.get("found_at", "")))

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(JOBS_PATH, "w") as f:
        json.dump(all_jobs, f, indent=1)

    meta = {
        "scanned_at": now_iso(),
        "repo": os.environ.get("GITHUB_REPOSITORY", ""),
        "added": added,
        "auto_approved": approved,
        "dropped_old": dropped_old,
        "dropped_not_a_fit": dropped_fit,
        "total": len(all_jobs),
        "min_score": min_score,
        "auto_approve_score": auto_approve_score,
        "max_age_days": max_age_days,
        "sources": per_source,
    }
    with open(META_PATH, "w") as f:
        json.dump(meta, f, indent=1)

    print(f"=== Done: {added} new | {approved} auto-approved | "
          f"{dropped_old} too old | {dropped_fit} not a fit | {len(all_jobs)} total ===")
    for s, c in sorted(per_source.items()):
        print(f"    {s:15s} fetched {c['fetched']:4d}  listed {c['kept']:4d}")


if __name__ == "__main__":
    main()
