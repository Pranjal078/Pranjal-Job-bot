"""
applications.py — Log job-application confirmation emails to a Google Sheet.

Reads confirmation mails from Gmail ("Thank you for applying", "Your
application was sent to ...", "Application received", ...) and appends one
row per new mail to a tab in the sheet named by the JOB_PIPELINE_SHEET_ID
secret / env var. Rows are de-duplicated by Gmail message ID, so re-running
is safe.

Columns:
    Logged At (UTC) | Email Date | Company | Role | Platform | Subject | Gmail Message ID

Rejection mails that reuse a "thank you for your application" subject are
skipped. Needs a token.json created by `python setup_gmail.py` with the
Sheets scope (setup_gmail.py requests it).
"""

import logging
import os
import re
from datetime import datetime, timezone
from email.utils import parseaddr
from urllib.parse import unquote

from bs4 import BeautifulSoup

from fetch.gmail_auth import (
    extract_html_body,
    extract_text_body,
    get_email_date,
    get_gmail_service,
    get_header,
    get_sheets_service,
    search_raw_messages,
)

logger = logging.getLogger("applications")

SHEET_ID_ENV = "JOB_PIPELINE_SHEET_ID"
HEADER = ["Logged At (UTC)", "Email Date", "Company", "Role", "Platform", "Subject", "Gmail Message ID"]
MSG_ID_COL = "G"

SUBJECT_PHRASES = [
    "thank you for applying",
    "thanks for applying",
    "your application was sent",
    "application received",
    "application submitted",
    "received your application",
    "successfully applied",
    "application confirmation",
    "thank you for your application",
    "thanks for your application",
    "thank you for your interest",
]

REJECTION_MARKERS = [
    "unfortunately",
    "not to move forward",
    "not be moving forward",
    "won't be moving forward",
    "will not be progressing",
    "decided to proceed with other",
    "pursue other candidates",
    "regret to inform",
    "not been selected",
    "not selected",
    "position has been filled",
]

# Ordered: first match wins. Named groups: company, role.
_SUBJECT_PATTERNS = [
    re.compile(r"your application was sent to (?P<company>.+)$", re.I),
    re.compile(r"(?:successfully )?applied (?:to|for) (?:the )?(?P<role>.+?) (?:at|with) (?P<company>.+)$", re.I),
    re.compile(r"thank(?:s| you) for (?:applying|your application|your interest) (?:to|for|in) (?:the )?(?P<role>.+?) "
               r"(?:position |role |job )?(?:at|with) (?P<company>.+)$", re.I),
    re.compile(r"thank(?:s| you) for (?:applying|your application|your interest) (?:to|at|with|in) (?P<company>.+)$", re.I),
    re.compile(r"thank(?:s| you) for (?:applying|your application) for (?:the )?(?P<role>.+?)(?: position| role)?$", re.I),
    re.compile(r"(?:application (?:received|submitted|confirmation)|we(?:'ve| have) received your application)"
               r"\s*(?:[:\-–|]|for)\s*(?:the )?(?P<role>.+?)(?:\s+(?:at|with|[-–|])\s+(?P<company>.+))?$", re.I),
]

_SENDER_NOISE = re.compile(
    r"\b(?:careers?|recruiting|recruitment|talent acquisition|talent|jobs?|hiring|team|hr|"
    r"no-?reply|noreply|notifications?|via workday|workday|greenhouse|lever|smartrecruiters)\b",
    re.I,
)


# Naukri sends one mail per batch: "You applied for 3 jobs on 30 Nov".
NAUKRI_APPLIED_RE = re.compile(r"^\s*you applied for \d+ jobs? on\b", re.I)


def build_query(lookback_days: int = 8) -> str:
    phrases = " OR ".join(f'subject:"{p}"' for p in SUBJECT_PHRASES)
    naukri = '(from:naukri.com subject:"you applied for")'
    return f"newer_than:{lookback_days}d ({phrases} OR {naukri})"


def _naukri_applied_jobs(html: str) -> list[tuple[str, str]]:
    """(role, company) pairs from a Naukri 'You applied for N jobs' mail.

    Only the jobs above "Track applications" are the ones applied to; the
    "Similar jobs for you" list below them is ignored.
    """
    soup = BeautifulSoup(html, "lxml")
    pairs: list[tuple[str, str]] = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        for _ in range(3):
            if "appliedjd" in href.lower():
                break
            href = unquote(href)
        if "appliedjd" not in href.lower():
            continue
        strings = list(a.stripped_strings)
        if strings:
            pair = (strings[0], strings[1] if len(strings) > 1 else "")
            if pair not in pairs:
                pairs.append(pair)
    if pairs:
        return pairs
    # Fallback on text layout: Applied on <date> | Role | Company | ... | Track applications
    parts = list(soup.stripped_strings)
    try:
        start = next(i for i, x in enumerate(parts) if x.lower().startswith("applied on"))
        end = next(i for i, x in enumerate(parts) if x.lower() == "track applications" and i > start)
    except StopIteration:
        return []
    block = [x for x in parts[start + 1:end] if not x.lower().startswith("applied on")]
    return [(block[i], block[i + 1] if i + 1 < len(block) else "") for i in range(0, len(block), 2)]


def _clean(value: str | None) -> str:
    value = (value or "").strip(" \t-–|:.,!\"'")
    value = re.sub(r"\s+", " ", value)
    return re.sub(r"^(?:the|a|an)\s+", "", value, flags=re.I)[:150]


def _company_from_sender(sender: str) -> str:
    name, addr = parseaddr(sender)
    cleaned = _clean(_SENDER_NOISE.sub(" ", name or ""))
    cleaned = re.sub(r"^(?:at|from|@)\s+", "", cleaned, flags=re.I)
    if cleaned and "@" not in cleaned:
        return cleaned
    domain = addr.split("@")[-1] if "@" in addr else ""
    parts = [p for p in domain.split(".") if p not in ("com", "co", "in", "io", "org", "net", "mail", "email", "jobs", "careers")]
    return parts[-1].capitalize() if parts else ""


def _platform(sender: str) -> str:
    _, addr = parseaddr(sender)
    domain = addr.split("@")[-1].lower() if "@" in addr else ""
    for key, label in (("linkedin", "LinkedIn"), ("naukri", "Naukri"), ("myworkday", "Workday"),
                       ("workday", "Workday"), ("greenhouse", "Greenhouse"), ("lever.co", "Lever"),
                       ("smartrecruiters", "SmartRecruiters"), ("eightfold", "Eightfold"),
                       ("oraclecloud", "Oracle HCM"), ("taleo", "Taleo"), ("iimjobs", "IIMJobs"),
                       ("indeed", "Indeed"), ("instahyre", "Instahyre")):
        if key in domain:
            return label
    return domain or "Email"


def extract_company_role(subject: str, sender: str = "") -> tuple[str, str]:
    """Best-effort (company, role) from the subject line, falling back to the sender name."""
    subject = re.sub(r"^(?:re|fwd?):\s*", "", (subject or "").strip(), flags=re.I)
    company = role = ""
    for pat in _SUBJECT_PATTERNS:
        m = pat.search(subject)
        if m:
            groups = m.groupdict()
            company = _clean(groups.get("company"))
            role = _clean(groups.get("role"))
            break
    if not company:
        company = _company_from_sender(sender)
    return company, role


def is_rejection(text: str) -> bool:
    low = (text or "").lower()
    return any(marker in low for marker in REJECTION_MARKERS)


def parse_confirmations(raw_bytes: bytes, message_id: str) -> list[dict]:
    """All sheet row dicts for one mail: several for a Naukri batch, else at most one."""
    subject = get_header(raw_bytes, "Subject")
    sender = get_header(raw_bytes, "From")
    if NAUKRI_APPLIED_RE.search(subject or "") and "naukri" in (sender or "").lower():
        html = extract_html_body(raw_bytes)
        pairs = _naukri_applied_jobs(html) if html else []
        date = get_email_date(raw_bytes)
        if not pairs:
            pairs = [("", "")]
        return [{
            "email_date": date,
            "company": _clean(company) or "Unknown",
            "role": _clean(role) or "Unknown",
            "platform": "Naukri",
            "subject": subject[:300],
            "message_id": f"{message_id}#{n}",
        } for n, (role, company) in enumerate(pairs, 1)]
    entry = parse_confirmation(raw_bytes, message_id)
    return [entry] if entry else []


def parse_confirmation(raw_bytes: bytes, message_id: str) -> dict | None:
    """Turn a confirmation email into a sheet row dict, or None if it isn't one."""
    subject = get_header(raw_bytes, "Subject")
    sender = get_header(raw_bytes, "From")
    if not any(p in subject.lower() for p in SUBJECT_PHRASES):
        return None

    body = extract_text_body(raw_bytes)
    if not body:
        html = extract_html_body(raw_bytes)
        body = BeautifulSoup(html, "lxml").get_text(" ", strip=True) if html else ""
    if is_rejection(f"{subject} {body}"):
        logger.debug("Skipping rejection mail: %s", subject)
        return None

    company, role = extract_company_role(subject, sender)
    return {
        "email_date": get_email_date(raw_bytes),
        "company": company,
        "role": role,
        "platform": _platform(sender),
        "subject": subject[:300],
        "message_id": message_id,
    }


def _to_row(entry: dict, logged_at: str) -> list[str]:
    return [logged_at, entry["email_date"], entry["company"], entry["role"],
            entry["platform"], entry["subject"], entry["message_id"]]


# ─────────────────────────────────────────────────────────────────────────────
# Google Sheets
# ─────────────────────────────────────────────────────────────────────────────

def _ensure_tab(sheets, sheet_id: str, tab: str) -> None:
    """Create the tab with a header row if it does not exist or is empty."""
    meta = sheets.spreadsheets().get(spreadsheetId=sheet_id, fields="sheets.properties.title").execute()
    titles = [s.get("properties", {}).get("title") for s in meta.get("sheets", [])]
    if tab not in titles:
        sheets.spreadsheets().batchUpdate(
            spreadsheetId=sheet_id,
            body={"requests": [{"addSheet": {"properties": {"title": tab}}}]},
        ).execute()
        logger.info("Created '%s' tab in the pipeline sheet", tab)
    first = sheets.spreadsheets().values().get(spreadsheetId=sheet_id, range=f"'{tab}'!A1:G1").execute()
    if not first.get("values"):
        sheets.spreadsheets().values().update(
            spreadsheetId=sheet_id, range=f"'{tab}'!A1", valueInputOption="RAW",
            body={"values": [HEADER]},
        ).execute()


def _logged_message_ids(sheets, sheet_id: str, tab: str) -> set[str]:
    resp = sheets.spreadsheets().values().get(
        spreadsheetId=sheet_id, range=f"'{tab}'!{MSG_ID_COL}2:{MSG_ID_COL}"
    ).execute()
    return {row[0] for row in resp.get("values", []) if row}


def _append_rows(sheets, sheet_id: str, tab: str, rows: list[list[str]]) -> None:
    sheets.spreadsheets().values().append(
        spreadsheetId=sheet_id, range=f"'{tab}'!A1", valueInputOption="RAW",
        insertDataOption="INSERT_ROWS", body={"values": rows},
    ).execute()


# ─────────────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────────────

def collect_confirmations(config: dict, gmail=None) -> list[dict]:
    """Read and parse application confirmation emails from Gmail."""
    tracking = config.get("application_tracking", {})
    gmail = gmail or get_gmail_service()
    if gmail is None:
        return []
    query = build_query(int(tracking.get("lookback_days", 8)))
    messages = search_raw_messages(gmail, query, max_results=int(tracking.get("max_emails", 50)))
    entries = []
    for msg_id, raw in messages:
        try:
            entries.extend(parse_confirmations(raw, msg_id))
        except Exception as e:
            logger.warning("Could not parse confirmation mail %s: %s", msg_id, e)
    entries.sort(key=lambda e: e["email_date"])
    return entries


def log_applications(config: dict, dry_run: bool = False, gmail=None, sheets=None) -> int:
    """
    Append new application confirmations to the pipeline sheet.

    Returns the number of rows appended (or that would be appended on a dry run).
    Never raises: errors are logged and 0 is returned.
    """
    tracking = config.get("application_tracking", {})
    if not tracking.get("enabled", True):
        logger.info("Application tracking disabled in config")
        return 0
    sheet_id = os.environ.get(SHEET_ID_ENV, "").strip()
    if not sheet_id and not dry_run:
        logger.info("%s not set — skipping application logging", SHEET_ID_ENV)
        return 0
    tab = tracking.get("sheet_tab", "Applications")

    try:
        entries = collect_confirmations(config, gmail=gmail)
        logger.info("Application tracking: %d confirmation mail(s) found", len(entries))
        if not entries:
            return 0

        logged_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
        if dry_run:
            print(f"\n📝 DRY RUN — application confirmations that would be logged to '{tab}' "
                  f"(sheet already-logged check skipped):")
            for e in entries:
                print(f"  • {e['email_date'][:10]}  {e['company'] or '?'} — {e['role'] or '?'}  [{e['platform']}]")
            return len(entries)

        sheets = sheets or get_sheets_service()
        if sheets is None:
            return 0
        _ensure_tab(sheets, sheet_id, tab)
        already = _logged_message_ids(sheets, sheet_id, tab)
        rows = [_to_row(e, logged_at) for e in entries if e["message_id"] not in already]
        if rows:
            _append_rows(sheets, sheet_id, tab, rows)
        logger.info("Application tracking: %d new row(s) appended, %d already logged",
                    len(rows), len(entries) - len(rows))
        return len(rows)
    except Exception as e:
        logger.error("Application logging failed: %s", e)
        return 0
