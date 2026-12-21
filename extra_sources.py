"""Optional third-party scrapers vendored under this repo, wired as Job Radar sources.

    internshala-scraper/   Internshala board (direct import, no proxy needed)
    indeed-scraper/        Indeed via Scrapy spiders (needs a ScrapeOps proxy key)
    wellfound-scraper/     Wellfound via Scrapy spider  (needs a ScrapeOps proxy key)

All three are OFF by default in config.yaml and need `requirements-extras.txt`
installed (they carry their own heavy dependencies: Scrapy, curl_cffi...).
Every adapter returns the same normalized job dicts as collectors.py, so the
rest of the pipeline (filters, scoring, dedup, alerts) works unchanged.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collectors import _job, parse_pay

ROOT = Path(__file__).parent
VENDOR = ROOT / "vendors"  # the three cloned scrapers, vendored as plain folders


def _missing(what, err):
    raise ValueError(f"{what} not available ({type(err).__name__}: {str(err)[:80]}): "
                     "install requirements-extras.txt and keep the cloned folder in the repo")


USAGE_PATH = ROOT / "state" / "extra_usage.json"  # proxy requests spent this month, per source


def _usage():
    try:
        return json.loads(USAGE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _record_usage(name, used):
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    u = {k: v for k, v in _usage().items() if k >= month}  # drop old months
    u.setdefault(month, {})
    u[month][name] = int(u[month].get(name, 0)) + int(used)
    try:
        USAGE_PATH.parent.mkdir(exist_ok=True)
        USAGE_PATH.write_text(json.dumps(u, indent=1, sort_keys=True), encoding="utf-8")
    except OSError:
        pass


def _run_scrapy(project_dir, args, source, max_requests, timeout=600):
    """Run `scrapy <args>` inside a vendored project; charge the real request count
    (from Scrapy's stats) to this month's proxy budget and return the JSON output."""
    out = Path(tempfile.mkdtemp(prefix="jr_")) / "out.json"
    cmd = [sys.executable, "-m", "scrapy", *args, "-O", str(out)]
    try:
        p = subprocess.run(cmd, cwd=str(project_dir), capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as e:
        _missing("scrapy", e)
    m = re.search(r"downloader/request_count:\s*(\d+)", p.stderr or "")
    _record_usage(source, int(m.group(1)) if m else max_requests)  # unknown count: charge the worst case
    if p.returncode != 0 or not out.exists():
        tail = (p.stderr or p.stdout or "").strip().splitlines()[-3:]
        raise ValueError("scrapy failed: " + " | ".join(tail)[:200])
    try:
        return json.loads(out.read_text(encoding="utf-8"))
    except Exception as e:
        raise ValueError(f"could not read scrapy output: {e}")


# ---------------- Internshala (direct import of the vendored package) ----------------
def internshala(cfg):
    src = VENDOR / "internshala-scraper"
    if not src.exists():
        raise ValueError("vendors/internshala-scraper/ is not in this repo")
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    try:
        from internshala import listings
    except Exception as e:
        _missing("internshala package", e)
    out = []
    pages = int(cfg.get("pages", 1))
    common = dict(query=cfg.get("query") or None, category=cfg.get("category") or None,
                  location=cfg.get("location") or None, work_from_home=cfg.get("work_from_home", True),
                  part_time=cfg.get("part_time"), min_stipend=cfg.get("min_stipend"))
    for page in range(1, pages + 1):
        res = listings.internships(page=page, **common)
        for it in res.get("internships") or []:
            st = it.get("stipend") or {}
            pay = (st.get("min") if not st.get("is_unpaid") and str(st.get("currency", "INR")).upper() == "INR"
                   and "month" in str(st.get("period", "monthly")) else None)
            ab = it.get("apply_by") or {}
            desc = " ".join(str(x) for x in [it.get("description") or "", " ".join(it.get("who_can_apply") or []),
                                            "Skills: " + ", ".join(it.get("skills") or []) if it.get("skills") else "",
                                            f"Apply by {ab.get('date')}" if ab.get("date") else ""])
            out.append(_job(f"ish:{it.get('id')}", it.get("title"), (it.get("company") or {}).get("name", "?"),
                            ", ".join(it.get("locations") or []), it.get("link"), "", desc, pay, kind="listed"))
    if not out:
        raise ValueError("internshala returned no internships for these filters")
    return out


# ---------------- Indeed (Scrapy project in indeed-scraper/) ----------------
def indeed(cfg):
    proj = VENDOR / "indeed-scraper"
    if not proj.exists():
        raise ValueError("vendors/indeed-scraper/ is not in this repo")
    key = cfg.get("scrapeops_api_key") or os.getenv("SCRAPEOPS_API_KEY")
    if not key:
        raise ValueError("indeed needs a ScrapeOps proxy key: set SCRAPEOPS_API_KEY (free plan at scrapeops.io)")
    spider = cfg.get("spider", "indeed_search")
    args = ["crawl", spider,
            "-a", f"keywords={cfg.get('keywords') or 'software engineer'}",
            "-a", f"locations={cfg.get('locations') or 'California'}",
            "-s", f"SCRAPEOPS_API_KEY={key}",
            "-s", f"CLOSESPIDER_PAGECOUNT={int(cfg.get('max_requests', 120))}"]
    rows = _run_scrapy(proj, args, "indeed", int(cfg.get("max_requests", 120)), timeout=int(cfg.get("timeout", 600)))
    out = []
    for r in rows[: int(cfg.get("max_items", 100))]:
        jk = r.get("jobkey")
        if not jk:
            continue
        loc = ", ".join(x for x in [r.get("jobLocationCity"), r.get("jobLocationState")] if x)
        sal = r.get("minSalary") or 0
        desc = " ".join(str(x) for x in [r.get("jobDescription") or "",
                                        f"Salary range: {sal}-{r.get('maxSalary')}" if sal else ""])
        out.append(_job(f"ind:{jk}", r.get("jobTitle"), r.get("company") or "?", loc,
                        f"https://www.indeed.com/viewjob?jk={jk}", "", desc, None, kind="listed"))
    if not out:
        raise ValueError("indeed returned no jobs (check proxy key / search terms)")
    return out


# ---------------- Wellfound (Scrapy project in wellfound-scraper/) ----------------
def wellfound(cfg):
    proj = VENDOR / "wellfound-scraper" / "job_scrape" / "wellfoundscrape"
    if not proj.exists():
        raise ValueError("vendors/wellfound-scraper/ is not in this repo")
    key = cfg.get("scrapeops_api_key") or os.getenv("SCRAPEOPS_API_KEY")
    if not key:
        raise ValueError("wellfound needs a ScrapeOps proxy key: set SCRAPEOPS_API_KEY (free plan at scrapeops.io)")
    kw = cfg.get("keyword") or "software engineer"
    args = ["crawl", "jobscrape", "-a", f"keyword_list={kw}",
            "-a", f"location={cfg.get('location') or 'united-states'}",
            "-s", f"SCRAPEOPS_API_KEY={key}",
            "-s", f"CLOSESPIDER_PAGECOUNT={int(cfg.get('max_requests', 80))}"]
    rows = _run_scrapy(proj, args, "wellfound", int(cfg.get("max_requests", 80)), timeout=int(cfg.get("timeout", 600)))
    out = []
    for r in rows[: int(cfg.get("max_items", 100))]:
        url = r.get("Jobcard page link")
        if not url:
            continue
        posted = ""
        try:  # their date is dd-mm-yyyy
            posted = datetime.strptime(r.get("Posted date") or "", "%d-%m-%Y").date().isoformat()
        except ValueError:
            pass
        desc = " ".join(str(x) for x in [r.get("Job description") or "", r.get("Skills") or "",
                                        f"Salary: {r.get('Minimum salary')}-{r.get('Maximun salary')}"
                                        if r.get("Minimum salary") else ""])
        pay = parse_pay(desc)  # only picks up INR figures; USD ranges stay in the text
        out.append(_job(f"wf:{r.get('Jobcard ID') or url}", r.get("Job title"), r.get("Company_name") or "?",
                        r.get("Location") or "", url, posted, desc, pay, kind="listed"))
    if not out:
        raise ValueError("wellfound returned no jobs (check proxy key / keyword)")
    return out


def _due(name, cfg):
    """True when this source last ran more than `every_hours` ago (0/absent = always).

    The full scan runs every few minutes in the radar loop, but these crawl whole
    sites (and Indeed/Wellfound spend ScrapeOps proxy requests), so they are
    throttled. The timestamps live in state/extra_runs.json, which is committed
    with the rest of the state, so the throttle survives between Actions runs."""
    every = float(cfg.get("every_hours", 0) or 0)
    if every <= 0:
        return True
    p = ROOT / "state" / "extra_runs.json"
    try:
        runs = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        runs = {}
    now = datetime.now(timezone.utc)
    budget = int(cfg.get("monthly_budget", 0) or 0)  # shared ScrapeOps quota is split per source in config
    if budget:
        spent = int((_usage().get(now.strftime("%Y-%m")) or {}).get(name, 0))
        if spent + int(cfg.get("max_requests", 0) or 0) > budget:
            print(f"[{name}] skipped: monthly proxy budget nearly used ({spent}/{budget})")
            return False
    last = runs.get(name)
    if last:
        try:
            if now - datetime.fromisoformat(last) < timedelta(hours=every):
                return False
        except ValueError:
            pass
    runs[name] = now.isoformat(timespec="seconds")
    try:
        p.parent.mkdir(exist_ok=True)
        p.write_text(json.dumps(runs, indent=1, sort_keys=True), encoding="utf-8")
    except OSError:
        pass
    return True


def _gated(name, fn):
    def wrapped(cfg):
        if not _due(name, cfg):
            print(f"[{name}] skipped: ran less than {cfg.get('every_hours')}h ago")
            return []
        return fn(cfg)
    return wrapped


SOURCES = {n: _gated(n, f) for n, f in (("internshala", internshala), ("indeed", indeed), ("wellfound", wellfound))}
