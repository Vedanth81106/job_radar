"""Fetch jobs from public ATS APIs / search APIs, extract pay, check whether a URL is still open."""
import html
import os
import random
import re
import threading
import time
import xml.etree.ElementTree as ET
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests

UA = {"User-Agent": "job-radar/1.0 (personal job search)"}
TIMEOUT = 20

CLOSED_PHRASES = [
    "no longer accepting", "no longer available", "no longer open", "position has been filled",
    "job has expired", "this job has expired", "applications are closed", "posting has been closed",
    "this position is closed", "job not found", "page not found", "this role has closed", "this listing has closed",
]


_HOST_LOCKS, _HOST_LAST, _REG = {}, {}, threading.Lock()


def _throttle(url, gap):
    """Space requests to the same host so a burst of boards/searches is not read as an attack (HTTP 429/503)."""
    host = urlparse(url).netloc
    with _REG:
        lock = _HOST_LOCKS.setdefault(host, threading.Lock())
    with lock:
        wait = _HOST_LAST.get(host, 0) + gap - time.time()
        if wait > 0:
            time.sleep(wait)
        _HOST_LAST[host] = time.time()


def polite(method, url, tries=3, gap=0.7, **kw):
    """requests with per-host spacing, and a short backoff (honouring Retry-After) when the site says slow down."""
    kw.setdefault("timeout", TIMEOUT)
    r = None
    for i in range(tries):
        _throttle(url, gap)
        r = requests.request(method, url, **kw)
        if r.status_code in (429, 503) and i < tries - 1:
            try:
                wait = float(r.headers.get("Retry-After", ""))
            except ValueError:
                wait = 0
            time.sleep(min(max(wait, 3 * (i + 1)) + random.random(), 20))
            continue
        break
    return r


def _get(url, **kw):
    r = polite("GET", url, headers=UA, **kw)
    r.raise_for_status()
    return r


# ---------------- pay helpers (INR only; most Indian intern posts don't list pay) ----------------
def to_month_inr(amount, interval=None):
    """Monthly INR from an amount. Unknown interval: below 2 lakh is read as monthly, above as yearly."""
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return None
    iv = str(interval or "").lower()
    if "hour" in iv or "day" in iv or "week" in iv:
        return None
    if "month" in iv:
        monthly = amount
    elif any(w in iv for w in ("year", "annual", "annum")):
        monthly = amount / 12
    else:
        monthly = amount if amount < 200000 else amount / 12
    return int(monthly) if monthly >= 1000 else None


_PAY = re.compile(r"(?:stipend|compensation|salary|ctc|remuneration)[^.\n]{0,80}?(?:₹|rs\.?|inr)\s?"
                  r"(\d[\d,]*(?:\.\d+)?)\s*(k|lakhs?|lpa|l)?\b(.{0,30})", re.S)


def parse_pay(text):
    """Find a stated stipend/salary in free text, e.g. 'Stipend: ₹50,000 per month' or 'CTC Rs 12 LPA'."""
    for m in _PAY.finditer((text or "").lower()):
        amt = float(m.group(1).replace(",", ""))
        unit, tail = m.group(2) or "", m.group(3) or ""
        if unit == "k":
            amt *= 1000
        elif unit:
            amt *= 100000
        annual = unit == "lpa" or any(w in tail for w in ("per annum", "/year", "per year", "annum", "p.a", "annual"))
        monthly = amt / 12 if annual else amt
        if monthly >= 1000:
            return int(monthly)
    return None


# ---------------- collectors ----------------
def _iso(v):
    """Posting time as an ISO string. Accepts ISO strings, dates, or epoch seconds / milliseconds."""
    if v in (None, ""):
        return ""
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, tz=timezone.utc).isoformat(timespec="seconds")
    return str(v)


def _job(jid, title, company, location, url, posted="", desc="", pay=None, kind="posted"):
    return {"id": jid, "title": title or "", "company": company, "location": location or "",
            "url": url or "", "posted": _iso(posted), "posted_kind": kind, "desc": (desc or "")[:3000], "stipend_inr_month": pay}


def greenhouse(slug):
    data = _get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs").json()
    return [_job(f"gh:{slug}:{j['id']}", j["title"], slug.title(), (j.get("location") or {}).get("name"),
                 j["absolute_url"], j.get("updated_at"), kind="updated") for j in data.get("jobs", [])]


def greenhouse_detail(slug, gid):
    """Full description + pay range for ONE Greenhouse posting (used only for likely matches)."""
    try:
        d = _get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{gid}",
                 params={"pay_transparency": "true"}).json()
    except Exception:
        return {}
    text = re.sub(r"<[^>]+>", " ", html.unescape(d.get("content") or ""))
    out = {"desc": re.sub(r"\s+", " ", text)[:4000]}
    for r in d.get("pay_input_ranges") or []:
        if str(r.get("currency_type", "")).upper() == "INR":
            pay = to_month_inr((r.get("min_cents") or 0) / 100)
            if pay:
                out["stipend_inr_month"] = pay
                break
    return out


def lever(slug):
    data = _get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"}).json()
    out = []
    for j in data:
        sr = j.get("salaryRange") or {}
        pay = to_month_inr(sr.get("min"), sr.get("interval")) if str(sr.get("currency", "")).upper() == "INR" else None
        out.append(_job(f"lv:{slug}:{j['id']}", j["text"], slug.title(), (j.get("categories") or {}).get("location"),
                        j["hostedUrl"], j.get("createdAt"), desc=j.get("descriptionPlain"), pay=pay))
    return out


def ashby(slug):
    data = _get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", params={"includeCompensation": "true"}).json()
    out = []
    for j in data.get("jobs", []):
        if not j.get("isListed", True):
            continue
        pay = None
        for c in (j.get("compensation") or {}).get("summaryComponents") or []:
            if c.get("compensationType") == "Salary" and str(c.get("currencyCode", "")).upper() == "INR":
                pay = to_month_inr(c.get("minValue"), c.get("interval"))
                break
        out.append(_job(f"ab:{slug}:{j['id']}", j["title"], slug.title(), j.get("location"), j.get("jobUrl"),
                        j.get("publishedAt"), j.get("descriptionPlain"), pay))
    return out


def adzuna(cfg):
    app_id, app_key = os.getenv("ADZUNA_APP_ID"), os.getenv("ADZUNA_APP_KEY")
    if not (app_id and app_key):
        return None
    out, seen = [], set()
    for q in cfg.get("queries", []):
        data = _get(f"https://api.adzuna.com/v1/api/jobs/{cfg.get('country', 'in')}/search/1", params={
            "app_id": app_id, "app_key": app_key, "what": q, "results_per_page": 50,
            "max_days_old": cfg.get("max_days_old", 3), "sort_by": "date"}).json()
        for j in data.get("results", []):
            if j["id"] in seen:
                continue
            seen.add(j["id"])
            real = str(j.get("salary_is_predicted", "0")) != "1" and j.get("salary_min")
            out.append(_job(f"az:{j['id']}", j["title"], (j.get("company") or {}).get("display_name", "?"),
                            (j.get("location") or {}).get("display_name"), j["redirect_url"],
                            j.get("created"), j.get("description"),
                            to_month_inr(j["salary_min"], "year") if real else None))
    return out


def themuse(cfg):
    """The Muse public API: every posting tagged level=Internship (no API key)."""
    out = []
    for page in range(cfg.get("pages", 5)):
        data = _get("https://www.themuse.com/api/public/jobs", params={"level": "Internship", "page": page}).json()
        for j in data.get("results", []):
            locs = ", ".join(l.get("name", "") for l in j.get("locations", []))
            out.append(_job(f"tm:{j['id']}", j.get("name"), (j.get("company") or {}).get("name", "?"), locs,
                            (j.get("refs") or {}).get("landing_page"), j.get("publication_date"),
                            re.sub(r"<[^>]+>", " ", j.get("contents") or "")))
        if page + 1 >= data.get("page_count", 0):
            break
    return out


def internscan(cfg):
    """InternScan (internscan.vercel.app): free, MIT-licensed feed of tech internships scraped daily from the
    official career portals of Google, Microsoft, Meta, NVIDIA, Qualcomm, Walmart and ~60 more employers.
    Jobs that employers pull are removed from the feed, so absence = closed."""
    data = _get(cfg.get("url", "https://internscan.vercel.app/in/api/active.json")).json()
    skip = set(cfg.get("exclude_categories") or [])
    rows = data.get("jobs") or []
    if not rows:
        raise ValueError("empty feed")  # never treat a glitchy empty feed as 'everything closed'
    out = []
    for j in rows:
        if j.get("category") in skip or not j.get("url"):
            continue
        job = _job(f"is:{j['url']}", j.get("title"), j.get("company"), ", ".join(j.get("locations") or []),
                   j["url"], j.get("posted"))
        job["tech_checked"] = True  # InternScan only lists engineering/tech roles
        out.append(job)
    return out


# ---------------- Workday (Visa, HPE, Nvidia, Salesforce... most big employers) ----------------
_WD = re.compile(r"https?://([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Za-z]{2}/)?([^/?#]+)", re.I)
WD_PAGES = 5  # default: 5 x 20 = 100 postings per site (override with pages: in config)


def _wd_age(text):
    """Workday only says 'Posted 3 Days Ago'. Returns (date or '', older_than_30_days)."""
    t = (text or "").lower()
    if "30+" in t:
        return "", True  # '30+ days ago' is NOT a date: never invent one
    if "today" in t:
        days = 0
    elif "yesterday" in t:
        days = 1
    else:
        m = re.search(r"(\d+)\s*day", t)
        if not m:
            return "", False
        days = int(m.group(1))
    ist = timezone(timedelta(hours=5, minutes=30))
    return (datetime.now(ist).date() - timedelta(days=days)).isoformat(), False


def _wd_posted(text):
    return _wd_age(text)[0]


WD_SEARCHES = ["intern india", "intern bangalore"]  # global lists hide India roles: ask Workday for India directly
LAST_NOTES = {}  # source -> short explanation shown in the report


def workday(entry):
    """entry: a Workday careers URL, or {url, name, searches, pages}. Reads the public job-search endpoint behind the page."""
    e = entry if isinstance(entry, dict) else {"url": entry}
    m = _WD.match(e["url"])
    if not m:
        raise ValueError("not a Workday careers URL")
    tenant, wd, site = m.groups()
    base = f"https://{tenant}.{wd}.myworkdayjobs.com"
    pages = int(e.get("pages", 3))
    seen, out, notes, capped = set(), [], [], False
    for term in e.get("searches", WD_SEARCHES):
        got = 0
        for page in range(pages):
            r = polite("POST", f"{base}/wday/cxs/{tenant}/{site}/jobs",
                       headers={**UA, "Content-Type": "application/json", "Accept": "application/json"},
                       json={"appliedFacets": {}, "limit": 20, "offset": page * 20, "searchText": term})
            r.raise_for_status()
            posts = r.json().get("jobPostings") or []
            for p in posts:
                path = p.get("externalPath") or ""
                if not path or path in seen:
                    continue
                seen.add(path)
                got += 1
                posted, old = _wd_age(p.get("postedOn"))
                job = _job(f"wd:{tenant}:{site}:{path}", p.get("title"), e.get("name") or tenant.title(),
                           p.get("locationsText"), f"{base}/en-US/{site}{path}", posted, kind="listed")
                job["old"] = old
                out.append(job)
            if len(posts) < 20:
                break
            if page == pages - 1:
                capped = True  # this search had more results than we read
        notes.append(f"'{term}' {got}")
    LAST_NOTES[f"wd:{tenant}/{site}"] = "searches: " + ", ".join(notes)
    for j in out:
        j["capped"] = capped
    return out


def workday_key(entry):
    m = _WD.match(entry["url"] if isinstance(entry, dict) else entry)
    return f"wd:{m.group(1)}/{m.group(3)}" if m else f"wd:{entry}"


# ---------------- Amazon (amazon.jobs public search; biggest India intern recruiter) ----------------
def _amazon_date(s):
    try:
        return datetime.strptime(" ".join(str(s).split()), "%B %d, %Y").date().isoformat()
    except ValueError:
        return ""


def amazon(cfg):
    """amazon.jobs search endpoint behind the careers site. Qualifications text is included, so the batch check works.
    Runs every query in `queries` (default: just `query`) and merges the results, newest first. For each query it tries
    several query forms (the site changes them) and uses the first that returns jobs."""
    queries = cfg.get("queries") or [cfg.get("query", "intern")]
    pages, notes, merged, seen = int(cfg.get("pages", 3)), [], [], set()
    worked = []
    for base_q in queries:
        variants = [
            {"base_query": base_q, "loc_query": "India", "country": "IND"},
            {"base_query": base_q, "normalized_country_code[]": "IND"},
            {"base_query": base_q + " india"},
            {"base_query": base_q, "loc_query": "India"},
        ]
        for v in variants:
            out = []
            for page in range(pages):
                try:
                    data = _get("https://www.amazon.jobs/en/search.json",
                                params={**v, "sort": "recent", "result_limit": 100, "offset": page * 100}).json()
                except Exception as e:
                    notes.append(f"{type(e).__name__}")
                    break
                jobs = data.get("jobs") or []
                if not jobs and page == 0:
                    notes.append(f"0 jobs (keys {list(data)[:5]}, hits {data.get('hits')})")
                for j in jobs:
                    path = j.get("job_path") or ""
                    if not path:
                        continue
                    text = " ".join(str(j.get(k) or "") for k in ("basic_qualifications", "description_short", "preferred_qualifications"))
                    out.append(_job(f"am:{j.get('id_icims') or path}", j.get("title"), "Amazon",
                                    j.get("normalized_location") or j.get("location"), "https://www.amazon.jobs" + path,
                                    _amazon_date(j.get("posted_date")), re.sub(r"<[^>]+>", " ", html.unescape(text)),
                                    kind="posted"))
                if len(jobs) < 100:
                    break
            if out:
                worked.append(f"'{base_q}' form {variants.index(v) + 1}: {len(out)}")
                capped = len(out) >= pages * 100
                for j in out:
                    j["capped"] = capped
                    if j["id"] not in seen:
                        seen.add(j["id"])
                        merged.append(j)
                break
    if merged:
        LAST_NOTES["amazon"] = "; ".join(worked)
        return merged
    raise ValueError("no results from any query form: " + "; ".join(notes)[:200])


def atlassian(cfg):
    """Atlassian's careers listing feed (best effort: shows under Source problems if the address changed)."""
    data = _get(cfg.get("url", "https://www.atlassian.com/endpoint/careers/listings")).json()
    rows = data if isinstance(data, list) else (data.get("jobs") or data.get("listings") or [])
    out = []
    for j in rows:
        jid = j.get("id") or (j.get("portalJobPost") or {}).get("id")
        if not jid:
            continue
        locs = j.get("locations") or j.get("location") or ""
        locs = ", ".join(locs) if isinstance(locs, list) else str(locs)
        out.append(_job(f"at:{jid}", j.get("title"), "Atlassian", locs, f"https://www.atlassian.com/company/careers/details/{jid}",
                        (j.get("portalJobPost") or {}).get("updatedDate"), "", kind="updated"))
    if not out:
        raise ValueError("no listings (feed address changed?)")
    return out


def interndoor_detail(url):
    """Open an InternDoor listing, find the company's own apply link, and read that page (batch, pay)."""
    try:
        r = requests.get(url, headers=UA, timeout=TIMEOUT)
        r.raise_for_status()
    except Exception:
        return {}
    out = {}
    for a in re.finditer(r"(?is)<a\s[^>]*?href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", r.text):
        href, label = html.unescape(a.group(1)).strip(), re.sub(r"<[^>]+>", " ", a.group(2))
        if href.startswith("http") and "interndoor.com" not in href and (re.search(r"apply", label, re.I) or "interndoor" in href.lower()):
            out["apply_url"] = href
            break
    if out.get("apply_url"):
        try:
            r2 = requests.get(out["apply_url"], headers=UA, timeout=TIMEOUT, allow_redirects=True)
            if r2.status_code < 400:
                t = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", r2.text)
                t = re.sub(r"<[^>]+>", " ", t)
                out["desc"] = re.sub(r"\s+", " ", html.unescape(t))[:4000]
        except Exception:
            pass
    return out


# ---------------- InternDoor (India engineering internships, listed within minutes) ----------------
def interndoor(cfg):
    """InternDoor RSS: newest engineering roles in India, incl. employers on Workday / Oracle / Greenhouse."""
    root = ET.fromstring(_get(cfg.get("url", "https://interndoor.com/feed.xml")).content)
    out = []
    for it in root.iter("item"):
        title = html.unescape(it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        desc = html.unescape(it.findtext("description") or "")
        role, _, company = title.rpartition(" \u2014 ")
        if not role:
            role, company = title, ""
        c = re.search(r"Company:\s*([^\u00b7\n]+)", desc)
        loc = re.search(r"Location:\s*([^\u00b7\n]+)", desc)
        try:
            pub = parsedate_to_datetime(it.findtext("pubDate")).isoformat(timespec="seconds")
        except Exception:
            pub = ""
        if not link:
            continue
        job = _job(f"id:{link}", role, (c.group(1).strip() if c else company), loc.group(1).strip() if loc else "",
                   link, pub, desc, kind="listed")
        job["role_from_desc"] = True  # generic titles like "Intern - HARMAN": judge the role by the description too
        out.append(job)
    if not out:
        raise ValueError("empty feed")  # a glitchy empty feed must never look like 'everything vanished'
    return out


# ---------------- LinkedIn (public "guest" job search: no login, newest first) ----------------
_LI_ROUND = 0
LI_SEARCH = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
LI_DETAIL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{}"
LI_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "en-IN,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml",
}
_REL = re.compile(r"(\d+)\s*(second|minute|hour|day|week|month)s?\s+ago", re.I)
_REL_SECS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800, "month": 2592000}


def _li_get(url, params=None):
    """GET with LinkedIn-friendly headers. LINKEDIN_PROXY (optional) routes it through a residential/home proxy,
    because LinkedIn often blocks datacenter IPs such as GitHub's runners."""
    proxy = os.getenv("LINKEDIN_PROXY")
    r = requests.get(url, params=params, headers=LI_HEADERS, timeout=TIMEOUT,
                     proxies={"http": proxy, "https": proxy} if proxy else None)
    if r.status_code in (403, 429, 999):
        raise ValueError(f"LinkedIn blocked this IP (HTTP {r.status_code}); set LINKEDIN_PROXY or run the radar from home / a VPS")
    r.raise_for_status()
    return r


def _li_text(chunk, cls):
    m = re.search(r'class="[^"]*' + cls + r'[^"]*"[^>]*>(.*?)</(?:h3|h4|span|a|time)>', chunk, re.S)
    return html.unescape(re.sub(r"<[^>]+>", " ", m.group(1))).strip() if m else ""


def parse_linkedin_cards(markup, now=None):
    """Turn the guest-search HTML into job dicts. The posting time comes from the relative text ('7 minutes ago')."""
    now = now or datetime.now(timezone.utc)
    out = []
    for chunk in re.split(r"<li[\s>]", markup)[1:]:
        m = re.search(r"jobPosting:(\d+)", chunk) or re.search(r"/jobs/view/[^\"?]*?(\d{6,})", chunk)
        if not m:
            continue
        jid = m.group(1)
        title = _li_text(chunk, "base-search-card__title") or _li_text(chunk, "sr-only")
        company = re.sub(r"\s+", " ", _li_text(chunk, "base-search-card__subtitle"))
        loc = re.sub(r"\s+", " ", _li_text(chunk, "job-search-card__location"))
        posted = ""
        t = re.search(r"<time[^>]*datetime=\"([^\"]+)\"[^>]*>(.*?)</time>", chunk, re.S)
        if t:
            rel = _REL.search(t.group(2))
            if rel:  # accurate to the minute for fresh posts, which is what the radar cares about
                posted = (now - timedelta(seconds=int(rel.group(1)) * _REL_SECS[rel.group(2).lower()])).isoformat(timespec="seconds")
            else:
                posted = t.group(1)
        if not title:
            continue
        out.append(_job(f"li:{jid}", title, company, loc, f"https://www.linkedin.com/jobs/view/{jid}", posted, kind="posted"))
    return out


def linkedin(cfg):
    """Newest LinkedIn postings for each configured search (sorted by date, only the last `max_age_seconds`)."""
    import time as _time
    age = int(cfg.get("max_age_seconds", 1800))
    out, seen, errors = [], set(), []
    global _LI_ROUND
    _LI_ROUND += 1
    for q in cfg.get("queries") or []:
        if _LI_ROUND % int(q.get("every_n", 1)) != 0 and _LI_ROUND != 1:
            continue  # lighter fallback searches run every Nth round to stay under LinkedIn's rate limit
        params = {"keywords": q["keywords"], "location": q.get("location", "India"), "f_TPR": f"r{age}",
                  "sortBy": "DD", "start": 0}
        if q.get("company_id"):
            params["f_C"] = q["company_id"]
        if q.get("internship_only", True):
            params["f_E"] = 1  # experience level: Internship
        try:
            for j in parse_linkedin_cards(_li_get(LI_SEARCH, params).text):
                if j["id"] not in seen:
                    seen.add(j["id"])
                    out.append(j)
        except Exception as e:
            errors.append(str(e)[:120])
            if "blocked" in str(e):
                break  # same IP, same answer: stop hammering
        _time.sleep(float(cfg.get("pause_seconds", 1)))
    if not out and errors:
        raise ValueError(errors[0])
    return out


def linkedin_detail(url):
    """Description text of one LinkedIn posting (used to check the graduation batch)."""
    m = re.search(r"(\d{6,})", url or "")
    if not m:
        return {}
    try:
        page = _li_get(LI_DETAIL.format(m.group(1))).text
    except Exception:
        return {}
    d = re.search(r'show-more-less-html__markup[^>]*>(.*?)</div>', page, re.S)
    text = html.unescape(re.sub(r"<[^>]+>", " ", d.group(1))) if d else ""
    return {"desc": re.sub(r"\s+", " ", text).strip()[:3000]}



LAST_STATS = {}  # source -> {fetched, capped} for the latest collect_all (shown in the daily report)


_ATS = [
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_app\?for=)?([a-z0-9_-]+)", re.I)),
    ("lever", re.compile(r"jobs\.(?:eu\.)?lever\.co/([a-z0-9_.-]+)", re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([a-z0-9_.-]+)", re.I)),
]


def learn_source(url, company=""):
    """From a job's apply link, work out which hiring system the company uses -> ('greenhouse', slug) etc., or None."""
    url = url or ""
    for kind, rx in _ATS:
        m = rx.search(url)
        if m and m.group(1).lower() not in ("embed", "jobs", "v1"):
            return kind, m.group(1).lower()
    m = _WD.match(url)
    if m:
        tenant, wd, site = m.groups()
        return "workday", {"url": f"https://{tenant}.{wd}.myworkdayjobs.com/{site}", "name": company or tenant.title()}
    return None


def collect_all(cfg, light=False, extra=None):
    """Returns (jobs, ok_sources, failed_sources). Only ATS sources are 'verifiable':
    if a job disappears from a board that loaded fine, it is closed."""
    comp = dict(cfg.get("companies") or {})
    for kind in ("greenhouse", "lever", "ashby"):  # boards the radar learned from InternDoor apply links
        comp[kind] = list(dict.fromkeys(list(comp.get(kind) or []) + list((extra or {}).get(kind) or [])))
    have = {workday_key(e) for e in comp.get("workday") or []}
    comp["workday"] = list(comp.get("workday") or []) + [e for e in (extra or {}).get("workday") or [] if workday_key(e) not in have]
    tasks = [(f"gh:{s}", greenhouse, s) for s in comp.get("greenhouse") or []]
    tasks += [(f"lv:{s}", lever, s) for s in comp.get("lever") or []]
    tasks += [(f"ab:{s}", ashby, s) for s in comp.get("ashby") or []]
    tasks += [(workday_key(e), workday, e) for e in comp.get("workday") or []]
    if light:  # burst mode: only the fast feeds (company boards and Workday change slowly and are many requests)
        tasks = []

    def run(t):
        key, fn, arg = t
        try:
            return key, fn(arg), None
        except Exception as e:  # one bad source must never kill the run
            return key, None, f"{type(e).__name__}: {str(e)[:100]}"

    jobs, ok, failed = [], set(), {}
    LAST_STATS.clear()
    with ThreadPoolExecutor(8) as ex:
        for key, res, err in ex.map(run, tasks):
            if err:
                failed[key] = err
                continue
            ok.add(key)
            capped = any([j.pop("capped", False) for j in res])  # list cut off: absence proves nothing
            LAST_STATS[key] = {"fetched": len(res), "capped": capped, "note": LAST_NOTES.pop(key, "")}
            for j in res:
                j.update(src=key, verifiable=not capped)
                jobs.append(j)

    try:  # optional vendored scrapers (internshala / indeed / wellfound), off unless enabled in config
        from extra_sources import SOURCES as EXTRA_SOURCES
    except Exception:
        EXTRA_SOURCES = {}
    for name, fn in (("internscan", internscan), ("amazon", amazon), ("interndoor", interndoor), ("adzuna", adzuna),
                     ("themuse", themuse), ("atlassian", atlassian), ("linkedin", linkedin), *EXTRA_SOURCES.items()):
        conf = cfg.get(name)
        if not conf or conf.get("enabled") is False:
            continue
        if light and name not in ("interndoor", "amazon", "linkedin"):
            continue  # fast lane: only the feeds that list new roles within minutes
        try:
            res = fn(conf)
            if res is not None:
                ok.add(name)
                capped = any([j.pop("capped", False) for j in res])
                LAST_STATS[name] = {"fetched": len(res), "capped": capped, "note": LAST_NOTES.pop(name, "")}
                for j in res:
                    j.update(src=name, verifiable=(name in ("internscan", "amazon", "atlassian")) and not capped)
                    jobs.append(j)
        except Exception as e:
            failed[name] = f"{type(e).__name__}: {str(e)[:100]}"

    # the same posting can come from several places: keep the most direct copy (company board > InternScan > InternDoor)
    def key(j):
        return re.sub(r"[^a-z0-9]", "", (j["company"] or "").lower()), re.sub(r"[^a-z0-9]", "", (j["title"] or "").lower())
    second = ("internscan", "interndoor", "linkedin")
    direct = {key(j) for j in jobs if j["src"] not in second}
    jobs = [j for j in jobs if j["src"] not in second or key(j) not in direct]
    scanned = {key(j) for j in jobs if j["src"] == "internscan"}
    jobs = [j for j in jobs if j["src"] != "interndoor" or key(j) not in scanned]
    return jobs, ok, failed


def check_url(url, closed_phrases=None, must_contain=None):
    """Returns ('open'|'closed'|'unknown', note)."""
    try:
        r = requests.get(url, headers=UA, timeout=TIMEOUT, allow_redirects=True)
    except Exception:
        return "unknown", "network error"
    if r.status_code in (404, 410):
        return "closed", f"HTTP {r.status_code}"
    if r.status_code >= 400:
        return "unknown", f"HTTP {r.status_code}"
    if "error=true" in r.url:  # Greenhouse redirects closed postings to the board with ?error=true
        return "closed", "redirected to board (posting removed)"
    text = r.text.lower()
    for p in (closed_phrases or []) + CLOSED_PHRASES:
        if p.lower() in text:
            return "closed", f'page says "{p}"'
    if must_contain and not all(m.lower() in text for m in must_contain):
        return "closed", "expected text not found on page"
    return "open", "page reachable"
