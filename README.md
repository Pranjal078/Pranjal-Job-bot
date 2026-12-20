# 🔔 Job Search Alert Bot

A daily-run bot that pulls fresh job listings from public APIs and feeds, deduplicates them, filters by your criteria, and delivers a digest to your Telegram (or email inbox).

**No LinkedIn login automation. No scraping of authenticated pages. No auto-apply.**

---

## Dec 2026 upgrade: ranked digest

- **Sources (most productive only):** LinkedIn, Naukri, iimjobs, Indeed and foundit are all read from
  the job mails already in your Gmail (`fetch/linkedin_email.py`, `fetch/naukri_email.py`,
  `fetch/board_emails.py`). The bot never opens those sites. Company career pages (Workday, Oracle,
  SmartRecruiters, Greenhouse, Workable, Eightfold/HSBC) are queried directly. RemoteOK and
  WeWorkRemotely stay as a remote side lane. The dead Indeed and iimjobs RSS fetchers were removed.
- **Experience guardrail (`experience:` in config.yaml):** core = band inside 1-4 years (1-3, 2-4, 3+);
  stretch = starts at 3 or below but runs past 4 (2-5, 3-6), sent in a capped "Stretch band" section;
  dropped = starts below 1 or above 3 (0-2, 4-7, 5+); no band stated = kept with a 10-point penalty.
- **Location priority (`location_priority:`):** Bengaluru pinned first; Delhi NCR, Hyderabad, Pune,
  Mumbai, Chennai and Remote (India) weighted by how many passing jobs each city had in the last 28 days.
- **JD matching (`score.py`):** Gemini splits each job description into must-haves and matches them
  against an evidence-tagged profile ([WORK] / [PROJECT] / [LEARNING]). It returns coverage, met and
  missing must-haves, one honest gap and which resume to send. Put your full profile in the
  `PROFILE_EVIDENCE` secret; the public default in `score.py` is deliberately generic.
- **Ranking (`rank.py`):** 0.40 fit + 0.20 coverage + 0.15 location + 0.10 target company or recruiter
  invite + 0.10 apply path + 0.05 freshness. Digest sections: 🎯 Apply today (75+), 👀 Worth a look
  (60+), 🧗 Stretch band. Lower scores are not sent. If AI scoring is unavailable, thresholds drop by 10.
- **Schedule:** twice daily, 08:13 and 18:13 IST.
- **Alerts to create yourself** (the bot only reads what arrives): iimjobs, Indeed and foundit saved
  searches for your lane titles in Bengaluru first, then Delhi NCR, Hyderabad and Pune.

## What It Does

Every day (configurable cron), the bot:
1. **Fetches** listings from 25 target company career pages (HSBC via Eightfold, PwC, Booz Allen, JPMC, Wells Fargo, Mastercard, Amex, Citi, Barclays, DB, Visa, PayPal, Walmart, Target, etc.), job platforms (RemoteOK, WeWorkRemotely, Indeed India, IIMJobs), and job-alert emails from LinkedIn and Naukri (job alerts + recruiter mails) read from Gmail.
2. **Filters & Verifies** by title keywords (including Technical Consulting and AI Consultant / GenAI Consultant / AI Solutions Analyst / AI Business Analyst), location (Gurugram/Delhi NCR, Bengaluru, Remote India only), experience (2–5 years), age (7 days), compensation floor (₹10 LPA), and live URL verification (rejects dead/404s, generic redirects, closed job postings).
3. **AI Scores** each filtered listing against two resume profiles — **Lane A: AI consulting and FinOps** and **Lane B: Data / Business Analyst** — using the Gemini API, blends that with rule-based scoring, and tags each job with the lane that fits better (a keyword-based lane tag is applied even without Gemini).
4. **Deduplicates** using a local SQLite database — you only see each listing once.
5. **Sends** two dedicated Telegram digests: one for **Company Career Pages** and one for **Job Platforms**, with the lane tag and an AI-generated one-line reason for each match.
6. **Logs applications**: application confirmation emails ("Thank you for applying", "Your application was sent to …") are appended to your job pipeline Google Sheet (`JOB_PIPELINE_SHEET_ID`).

---

## Project Structure

```
Job_search_bot/
├── config.yaml              ← Edit this to change your criteria
├── main.py                  ← Orchestrator (fetch → filter → AI score → store → notify)
├── filter.py                ← Keyword / location / exp / live URL / ranking logic
├── score.py                 ← Gemini AI relevance scoring (profile-based LLM scoring)
├── store.py                 ← SQLite dedup store
├── notify.py                ← Telegram two-message split + email fallback
├── applications.py          ← Application confirmation mails → Google Sheet
├── setup_gmail.py           ← One-time Gmail + Sheets OAuth2 setup
├── requirements.txt
├── .env.example             ← Copy to .env and fill in credentials
├── fetch/
│   ├── company_careers.py   ← 24 company career fetchers (Workday, Oracle, SmartRecruiters, etc.)
│   ├── indeed.py            ← Indeed India public RSS feed
│   ├── iimjobs.py           ← IIMJobs public analytics & consulting RSS
│   ├── naukri_email.py      ← Parse Naukri alerts, recruiter invites and digests (Gmail API)
│   ├── gmail_auth.py        ← Shared Google OAuth token, Gmail + Sheets helpers
│   ├── remoteok.py          ← RemoteOK public JSON API
│   ├── weworkremotely.py    ← We Work Remotely RSS
│   ├── linkedin_email.py    ← Parse LinkedIn job-alert emails (Gmail API)
│   ├── wellfound.py         ← Stub (API unavailable)
│   └── gulf.py              ← Gulf/Middle East public feeds (disabled)
├── tests/
│   ├── test_filter.py
│   ├── test_score.py        ← Gemini AI scoring tests (mocked API)
│   ├── test_ranking.py      ← Relevance scoring & profile ranking tests
│   ├── test_two_message_split.py ← Telegram two-message split & badge tests
│   ├── test_visa_and_live_filter.py ← Dead URL, generic redirect & closed text tests
│   ├── test_company_careers.py
│   ├── test_store.py
│   ├── test_fetch_remoteok.py
│   ├── test_naukri_email.py   ← Naukri alert/recruiter email parsing
│   ├── test_hsbc_eightfold.py ← HSBC Eightfold fetcher (mocked HTTP)
│   ├── test_targeting.py      ← AI titles, 2–5 YOE band, location rules
│   ├── test_lanes.py          ← Lane A / Lane B scoring and tags
│   └── test_applications.py   ← Application mails → Google Sheet
└── .github/workflows/
    └── daily_job_alert.yml  ← GitHub Actions cron
```

---

## One-Command Setup (recommended)

After `pip install -r requirements.txt`, with `credentials.json` in the folder and the GitHub CLI logged in (`gh auth login`):

```bash
python bootstrap.py --resume-a path/to/ai_resume.pdf --resume-b path/to/finops_resume.pdf
# or pick both from a folder (e.g. iCloud Drive) by file name; .pdf, .docx, .txt and .md all work:
python bootstrap.py --resume-dir "~/Library/Mobile Documents/com~apple~CloudDocs/Resume"
```

It enables the Gmail and Sheets APIs (if `gcloud` is installed), signs you in to Google once, creates a **Job Pipeline** sheet, saves the GitHub secrets (`GMAIL_TOKEN_JSON`, `GMAIL_CREDENTIALS_JSON`, `JOB_PIPELINE_SHEET_ID`, `RESUME_LANE_A`, `RESUME_LANE_B`), and runs a local dry run. Resume text is kept in secrets, not in this public repo. Add `--enable-schedule` to switch the daily workflow back on.

When Telegram warns that the Gmail token is expiring (every 7 days while your OAuth app is in Testing mode), run:

```bash
python bootstrap.py --token-only
```

---

## Quick Start (Local)

### 1. Clone and install

```bash
git clone https://github.com/YOUR_USERNAME/job-search-bot.git
cd job-search-bot

python3.11 -m venv venv
source venv/bin/activate      # Windows: venv\Scripts\activate

pip install -r requirements.txt
```

### 2. Configure credentials

```bash
cp .env.example .env
# Open .env and fill in your keys (see "API Keys" section below)
```

### 3. Edit your criteria

Open `config.yaml` and adjust:
- `filters.title_keywords` — job titles you're looking for
- `filters.locations` — locations to include
- `filters.comp_floor_lpa` — compensation floor (INR LPA)
- `sources.*` — enable/disable individual sources
- `notification.channel` — `telegram` or `email`

### 4. Dry run (no notifications)

```bash
python main.py --dry-run
```

This fetches real data, applies filters, and prints the digest to your terminal. Nothing is written to the database. Perfect for testing.

### 5. Test a single source

```bash
python main.py --source remoteok --dry-run
python main.py --source weworkremotely --dry-run
python main.py --source company_careers --dry-run
python main.py --source linkedin_email --dry-run
python main.py --source naukri_email --dry-run
python main.py --applications-only --dry-run   # application rows that would go to the sheet
```

### 6. Full run

```bash
python main.py
```

### 7. Check stats

```bash
python main.py --stats
```

---

## API Keys Needed

### Telegram Bot (required for Telegram notifications)

1. Open Telegram and message [@BotFather](https://t.me/botfather)
2. Send `/newbot`, follow the prompts → get your **Bot Token**
3. Message your new bot once to activate the chat
4. Get your **Chat ID** by messaging [@userinfobot](https://t.me/userinfobot)
5. Add to `.env`:
   ```
   TELEGRAM_BOT_TOKEN=1234567890:ABCdefGHIjklMNO...
   TELEGRAM_CHAT_ID=123456789
   ```

### Gmail + Sheets API — LinkedIn/Naukri alert emails and the application log

Needed for `sources.linkedin_email`, `sources.naukri_email` and `application_tracking` in `config.yaml`.

1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create a project (or use an existing one)
3. **Enable the Gmail API and the Google Sheets API**: APIs & Services → Enable APIs
4. **Create OAuth2 credentials**:
   - APIs & Services → Credentials → Create Credentials → OAuth client ID
   - Application type: **Desktop app**
   - Download the JSON → save as `credentials.json` in project root
5. Run the setup script:
   ```bash
   python setup_gmail.py
   ```
   This opens a browser, asks you to sign in with Google, and saves `token.json`.

   If you already had a `token.json` from before the Sheets feature, re-run the script: it detects the missing Sheets scope and asks you to authorize again.

> **Privacy**: The bot requests `gmail.readonly` (read-only Gmail) and `spreadsheets` (to append rows to your pipeline sheet). It only searches for LinkedIn job alerts (`jobalerts-noreply@linkedin.com`), mail from `naukri.com`, and application confirmation subjects. It never modifies or deletes your email.

### Job pipeline Google Sheet — application log

1. Create (or pick) a Google Sheet and copy its ID from the URL: `https://docs.google.com/spreadsheets/d/<SHEET_ID>/edit`
2. Set `JOB_PIPELINE_SHEET_ID=<SHEET_ID>` in `.env` (and as a GitHub secret).
3. Each run appends one row per new confirmation mail to the `Applications` tab (created with a header if missing): Logged At, Email Date, Company, Role, Platform, Subject, Gmail Message ID. Rows are de-duplicated by Gmail message ID; rejection mails are skipped.

### SMTP Email (optional fallback)

If you prefer email over Telegram, or as a fallback:

```
SMTP_USER=yourname@gmail.com
SMTP_PASSWORD=your_app_password   # Gmail: 16-char App Password (not your main password)
SMTP_TO=yourname@gmail.com
```

For Gmail App Passwords: [Google Account → Security → 2-Step Verification → App passwords](https://myaccount.google.com/apppasswords)

### Gemini API Key (optional — for AI scoring)

The bot can use Google's Gemini API to AI-score each filtered listing for profile relevance. Without this key, the bot still works fine using rule-based scoring only.

1. Go to [Google AI Studio](https://aistudio.google.com/app/apikey)
2. Click **Create API Key** → copy the key
3. Add to `.env`:
   ```
   GEMINI_API_KEY=AIzaSy...your-key-here
   ```
4. For GitHub Actions, add `GEMINI_API_KEY` as a repository secret.

**How it works:**
- After keyword/experience/freshness filters, each surviving listing is scored by Gemini (model: `gemini-3.6-flash` by default).
- The LLM receives your profile summary + the job's title/company/description and returns a 0-100 relevance score with a one-line reason.
- Final score = 40% rule-based + 60% AI. Each Telegram listing shows a `🤖` AI reason line.
- Cost control: capped at 30 API calls per run (configurable in `config.yaml`). Falls back gracefully to rule-based scoring if the API fails or key is missing.

**Model options** (set in `config.yaml` under `ai_scoring.model`):
- `gemini-3.6-flash` (default) — fast & free-tier friendly
- `gemini-2.5-pro` — higher quality, uses paid quota faster

---

## GitHub Actions Setup (Free, No Server)

The bot runs for free on GitHub Actions — no server needed.

### Step 1: Push to GitHub

```bash
git init
git add .
git commit -m "Initial commit"
git remote add origin https://github.com/YOUR_USERNAME/job-search-bot.git
git push -u origin main
```

> ⚠️ Make sure `.gitignore` is committed first so `.env`, `token.json`, and `credentials.json` are **never pushed**.

### Step 2: Add GitHub Secrets

Go to your repo → **Settings** → **Secrets and variables** → **Actions** → **New repository secret**

| Secret Name | Value |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Your Telegram bot token |
| `TELEGRAM_CHAT_ID` | Your Telegram chat ID |
| `GMAIL_TOKEN_JSON` | Full contents of `token.json` (see below) |
| `GMAIL_CREDENTIALS_JSON` | Full contents of `credentials.json` |
| `SMTP_USER` | Your email (if using email fallback) |
| `SMTP_PASSWORD` | Your App Password |
| `SMTP_TO` | Destination email |
| `GEMINI_API_KEY` | Google AI Studio API key (optional, for AI scoring) |
| `JOB_PIPELINE_SHEET_ID` | ID of the Google Sheet for the application log |

**To get `GMAIL_TOKEN_JSON`:**
```bash
cat token.json   # Copy the entire JSON output and paste as the secret value
```

### Step 3: Enable the workflow

The workflow is in `.github/workflows/daily_job_alert.yml`.
It runs at **06:00 UTC daily (11:30 AM IST)**.

To trigger it manually:
1. Go to your repo → **Actions** → **Daily Job Alert**
2. Click **Run workflow** → optionally enable dry run or select a source

### Step 4: Adjust the cron time

Edit `.github/workflows/daily_job_alert.yml`:
```yaml
- cron: '0 6 * * *'   # Change to your preferred UTC time
```
Use [crontab.guru](https://crontab.guru) to calculate your time.

---

## Digest Format (Telegram v2)

The bot delivers alerts as **two separate, dedicated Telegram messages**:

### Message 1: 🏢 Company Career Pages
Direct postings from target enterprise career sites (PwC, Oliver Wyman, Booz Allen Hamilton, Roland Berger, Kearney, JPMorgan Chase, Wells Fargo, Mastercard, American Express, Citi, Barclays, Deutsche Bank, Visa, PayPal, Walmart Global Tech, Target, Fractal Analytics, Tiger Analytics, Genpact, WNS, Freshworks, PhonePe, Razorpay, Swiggy, etc.):

```
🏢 Company Career Pages Digest — 2024-01-15 06:00 UTC
📋 5 new listing(s) found

── Wells Fargo Careers ──
• ⭐ Business Analyst II @ Wells Fargo
  📍 Bangalore, India  💰 —  📅 Jan 14

── Mastercard Careers ──
• ⭐ ✈️ [Visa/Relocation] Senior Analyst, Payments @ Mastercard
  📍 Gurgaon, India  💰 —  📅 Jan 13
```

### Message 2: 🌐 Job Platforms
Matches from RemoteOK, WeWorkRemotely, LinkedIn and Naukri alert emails, **Indeed India**, and **IIMJobs**:

```
🌐 Job Platforms Digest — 2024-01-15 06:00 UTC
📋 4 new listing(s) found

── Indeed ──
• ⭐ Product Analyst @ FinTech Venture
  📍 Gurgaon, India  💰 —  📅 Jan 15

── IIMJobs ──
• ⭐ Analytics Consultant @ Top Tier Consulting
  📍 Delhi NCR  💰 18-24 LPA ✅  📅 Jan 14

── RemoteOK ──
• Data Analyst @ Stripe
  📍 Remote  💰 $90,000 – $120,000 USD/yr ✅  📅 Jan 14
```

### Visual Badges & Ranking
- **`⭐` (Top Match)**: Highlighted listing scored >= 60 on composite profile fit (2–5 YOE, target titles, target company pedigree, banking/fintech/consulting domain). Top-scoring jobs are ranked first in every message.
- **`🎯 Lane A / Lane B`**: Which resume fits better — Lane A (AI consulting and FinOps) or Lane B (Data / Business Analyst). With Gemini enabled, both lane scores are shown, e.g. `(A 35 / B 88)`. Edit the lane summaries under `resume_lanes` in `config.yaml`.
- **`✈️ [Visa/Relocation]`**: Mentions visa sponsorship or relocation assistance.
- **`💰✅`**: Meets or exceeds the configured compensation floor (`comp_floor_lpa`).
- **Dead URL Filter**: Every listing is verified live (rejects HTTP >= 400, generic landing page redirects, and closed job postings) before delivery.

---

## Customizing Sources

### Add a new company career page

In `fetch/company_careers.py`:
1. Write a `_fetch_yourcompany()` function
2. Add it to `_FETCHERS = { "yourcompany": _fetch_yourcompany }`
3. Add an entry to `company_targets` in `config.yaml`:
   ```yaml
   - name: Your Company
     type: yourcompany
     enabled: true
   ```

### Disable a source

In `config.yaml`, set it to `false`:
```yaml
sources:
  company_careers: false   # Skip all company career pages
```

---

## Running Tests

```bash
pip install -r requirements.txt
python -m pytest tests/ -v
```

Expected output:
```
tests/test_filter.py::TestUrlHash::test_same_url_same_hash PASSED
tests/test_filter.py::TestKeywordMatching::test_exact_match PASSED
... (all tests)
tests/test_store.py::TestJobStoreConnect::test_creates_db_file PASSED
tests/test_fetch_remoteok.py::TestRemoteOKFetch::test_returns_normalized_jobs PASSED
```

---

## Troubleshooting

| Problem | Fix |
|---|---|
| No jobs found | Run `--dry-run` and check logs for filter stats. Broaden keywords or locations in `config.yaml`. |
| Telegram not sending | Check `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `.env`. Make sure you've messaged your bot first. |
| Gmail auth error | Re-run `python setup_gmail.py`. Token may have been revoked. |
| Company career page returning 0 jobs | That company's public API endpoint may have changed. Check logs for warnings. |
| `ImportError` | Make sure your virtualenv is active and `pip install -r requirements.txt` completed. |
| GitHub Actions: "token.json not found" | Ensure `GMAIL_TOKEN_JSON` secret is set in GitHub repo settings. |

---

## What's Explicitly Out of Scope

- ❌ Auto-apply to any job listing
- ❌ Resume tailoring or cover letter generation
- ❌ LinkedIn login or any LinkedIn write actions
- ❌ Scraping of authenticated/JS-rendered pages
- ❌ Wellfound (no public API — stub exists for future use)
- ❌ Naukri's internal search API (against Naukri's terms) — Naukri jobs come only from alert/recruiter emails in your Gmail

---

## License

MIT — do whatever you want, just don't auto-apply to jobs with it.
