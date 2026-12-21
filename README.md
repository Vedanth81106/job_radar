# Job Radar

Scans company career boards (Greenhouse, Lever, Ashby), an optional job-search API and any pages you
watch. Emails you instantly for strong matches, tells you when a posting closes, and sends a daily
digest at 08:00 IST. Runs free on GitHub Actions.

## Setup (10 minutes)

1. **Create a GitHub repo** and push this folder.
   - Public repo: unlimited Actions minutes, so the 10-minute schedule is fine.
   - Private repo: 2,000 free minutes/month, so change `*/10` to `*/30` in `scan.yml`.
2. **Gmail App Password:** turn on 2-Step Verification, then create one at
   <https://myaccount.google.com/apppasswords>.
3. **Repo → Settings → Secrets and variables → Actions**, add:
   | Secret | Value |
   |---|---|
   | `GMAIL_ADDRESS` | the Gmail that sends the mail |
   | `GMAIL_APP_PASSWORD` | the 16-character app password |
   | `NOTIFY_TO` | (optional) where to receive; defaults to `GMAIL_ADDRESS` |
   | `GEMINI_API_KEY` | (optional) smarter screening, deadline + eligibility extraction |
   | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | (optional) instant phone push via @BotFather |
   | `ADZUNA_APP_ID`, `ADZUNA_APP_KEY` | (optional) wider job search |
4. **Actions tab → scan → Run workflow** with `command = test`. You should get a test email.
5. Run `scan` once manually. The first run only builds a baseline (no alert flood). From then on it
   alerts on new matches, and the digest arrives daily.

Edit `config.yaml` to add companies, change keywords or locations, or add `watch_urls`.

## Local run

```bash
pip install -r requirements.txt
python agent.py scan      # without secrets, emails are printed instead of sent
python agent.py digest
```

## How "is it open?" works
- ATS boards: if a job vanishes from a board that loaded fine, it is marked closed.
- Search-API jobs: the daily digest re-opens each posting page and looks for 404s, removal redirects
  and phrases like "no longer accepting applications".
- Watch URLs: you get an alert whenever the status flips open ↔ closed.

## Limits
- LinkedIn is polled directly every ~90 s (fast lane), so new LinkedIn postings reach you in about 2-5 minutes.
  LinkedIn often blocks GitHub's datacenter IPs. If `linkedin` appears under "Source problems", add a `LINKEDIN_PROXY`
  secret (residential/home proxy URL) or run `python agent.py loop` on your own PC or a small VPS.
- Other sources: company boards and Workday are scanned every ~9 minutes (full scan), not in seconds.
- Google, Microsoft and Amazon use custom portals with no public API. Use `watch_urls` and the
  career site's own email alerts for those.
- Wrong company slugs are harmless and are listed under "Source problems" in the digest.

## Credits

This project builds on other people's work. Thank you:

- **Job Radar** - the original project this repo was cloned from: [AJ-design19/Job_Radar](https://github.com/AJ-design19/Job_Radar)
- **Indeed Scrapy spider** - [python-scrapy-playbook/indeed-python-scrapy-scraper](https://github.com/python-scrapy-playbook/indeed-python-scrapy-scraper) (by ScrapeOps, from their [Python Scrapy playbook](https://scrapeops.io/python-scrapy-playbook/))
- **Internshala scraper** - [omkarcloud/internshala-scraper](https://github.com/omkarcloud/internshala-scraper), MIT License, Copyright (c) 2026 Chetan Jain
- **Wellfound scraper** - [midhun-m-i/wellfound-jobs-scraper](https://github.com/midhun-m-i/wellfound-jobs-scraper), MIT License, Copyright (c) 2024 Midhun M I
- **ScrapeOps Proxy** - the proxy service Indeed/Wellfound scraping runs through: [scrapeops.io](https://scrapeops.io/)

The three scrapers live in `vendors/` with their original LICENSE files kept intact. Their code was only lightly patched (search parameters made configurable); the scraping logic is theirs.
