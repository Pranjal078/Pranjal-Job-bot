"""
fetch/board_emails.py — iimjobs, Indeed and foundit jobs read from your own Gmail.

Replaces fetch/iimjobs.py and fetch/indeed.py, whose RSS feeds no longer work
(Indeed has no public read API; the iimjobs RSS URL fails). Like the LinkedIn and
Naukri readers, this only parses mail the boards already sent to your inbox:
it never opens those sites or logs in.

Formats handled (checked against real mails, Dec 2026):
  * iimjobs recommendation / job-feed mails: one link per job card whose text is
    "<Title> [☆] <Company> · <x-y> Yrs · <City>", pointing (via a cm.iimjobs.com
    tracker) to www.iimjobs.com/j/<slug>-<id>.
  * Indeed match mails ("<Title> @ <Company>"): title, company and location follow
    the "This is a bad match" link, then a "Job description preview".
    Multi-job Indeed alert mails: each job title is its own link, followed by the
    company and location lines.
  * foundit recruiter invites: "Job Title:", "Experience:", "Location:" and
    "Skills Required:" fields. The apply link carries a login token, so the URL
    stored is the Gmail message link instead.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import parse_qs, unquote, urlparse

from bs4 import BeautifulSoup

from fetch.gmail_auth import (
    extract_html_body,
    get_email_date,
    get_gmail_service,
    get_header,
    search_raw_messages,
)

logger = logging.getLogger(__name__)

QUERIES = {
    "iimjobs": "from:iimjobs.com newer_than:3d -subject:(applied OR application OR OTP OR password)",
    "indeed": "from:indeed.com newer_than:3d -subject:(applied OR application OR password OR verify)",
    "foundit": "(from:foundit.in OR from:monsterindia.com) newer_than:3d "
               "-subject:(profile OR ranking OR password OR OTP OR applied)",
}
SOURCE = {"iimjobs": "iimjobs (Email)", "indeed": "Indeed (Email)", "foundit": "foundit (Email)"}

_IIM_JOB_RE = re.compile(r"iimjobs\.com/j/[a-z0-9\-]+-(\d{5,9})", re.IGNORECASE)
_CARD_META_RE = re.compile(r"^(?P<company>.+?)\s*·\s*(?P<exp>\d{1,2}\s*-\s*\d{1,2}\s*Yrs?)\s*·\s*(?P<loc>.+)$",
                           re.IGNORECASE)


def _gmail_link(message_id: str | None) -> str:
    return f"https://mail.google.com/mail/u/0/#all/{message_id}" if message_id else ""


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip()


def _redirect_target(href: str) -> str:
    """Unwrap tracker links that carry the real URL in a `redirect` parameter."""
    q = parse_qs(urlparse(href).query)
    target = (q.get("redirect") or [""])[0]
    return unquote(target) if target else href


# ── iimjobs ────────────────────────────────────────────────────────────────

def parse_iimjobs(html: str, email_date: str, message_id: str | None = None) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    jobs, seen = [], set()
    text_lines = [_clean(s) for s in soup.get_text("\n").split("\n") if _clean(s)]
    for a in soup.find_all("a"):
        target = _redirect_target(a.get("href", ""))
        m = _IIM_JOB_RE.search(target)
        if not m or m.group(1) in seen:
            continue
        lines = [_clean(x) for x in a.get_text("\n").split("\n") if _clean(x) and _clean(x) != "☆"]
        meta_idx = next((i for i, x in enumerate(lines) if _CARD_META_RE.match(x)), None)
        if meta_idx is None or meta_idx == 0:
            continue
        meta = _CARD_META_RE.match(lines[meta_idx])
        title = " ".join(lines[:meta_idx]).replace("☆", "").strip()
        seen.add(m.group(1))
        # A featured card carries "Description: ..." right after it in the mail.
        desc = ""
        try:
            i = text_lines.index(lines[meta_idx])
            nxt = text_lines[i + 1] if i + 1 < len(text_lines) else ""
            if nxt.lower().startswith("description:"):
                desc = nxt[len("description:"):].strip()
        except ValueError:
            pass
        jobs.append({
            "title": title[:200],
            "company": meta.group("company").strip(),
            "location": meta.group("loc").strip(),
            "experience": meta.group("exp"),
            "url": f"https://www.iimjobs.com/j/{target.split('/j/')[1].split('?')[0]}",
            "posted_date": email_date,
            "source": SOURCE["iimjobs"],
            "comp_if_available": None,
            "description": desc,
        })
    return jobs


# ── Indeed ─────────────────────────────────────────────────────────────────

_INDEED_SUBJECT_RE = re.compile(r"^(?P<title>.+?)\s+@\s+(?P<company>.+)$")
_INDEED_SKIP = {"view job", "this is a bad match", "learn more", "yes", "no", "edit profile",
                "pause these emails", "help centre", "help center", "indeed", "privacy policy",
                "terms", "unsubscribe", "add work experience", "apply now", "see more jobs"}


def parse_indeed(html: str, subject: str, email_date: str, message_id: str | None = None) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    lines = [_clean(s) for s in soup.get_text("\n").split("\n") if _clean(s)]
    view = next((a.get("href") for a in soup.find_all("a")
                 if _clean(a.get_text()).lower() == "view job"), None)
    m = _INDEED_SUBJECT_RE.match(subject or "")
    jobs = []
    if m and "this is a bad match" in [l.lower() for l in lines]:
        i = [l.lower() for l in lines].index("this is a bad match")
        block = lines[i + 1:i + 4]
        title = block[0] if block else m.group("title")
        company = block[1] if len(block) > 1 else m.group("company")
        location = block[2] if len(block) > 2 else ""
        desc = ""
        low = [l.lower() for l in lines]
        if "job description preview" in low:
            desc = lines[low.index("job description preview") + 1]
        jobs.append({
            "title": title[:200], "company": company, "location": location,
            "url": view or _gmail_link(message_id), "posted_date": email_date,
            "source": SOURCE["indeed"], "comp_if_available": None, "description": desc[:1500],
        })
        return jobs
    # Multi-job alert mail: each title is a link to the job, followed by company and location lines.
    for a in soup.find_all("a"):
        title = _clean(a.get_text())
        href = a.get("href", "")
        if not title or title.lower() in _INDEED_SKIP or "indeed" not in href or len(title) > 120:
            continue
        try:
            i = lines.index(title)
        except ValueError:
            continue
        company = lines[i + 1] if i + 1 < len(lines) else ""
        location = lines[i + 2] if i + 2 < len(lines) else ""
        if not company or company.lower() in _INDEED_SKIP or not re.search(r"[A-Za-z]", location):
            continue
        if any(j["title"] == title and j["company"] == company for j in jobs):
            continue
        jobs.append({
            "title": title, "company": company, "location": location, "url": href,
            "posted_date": email_date, "source": SOURCE["indeed"], "comp_if_available": None,
            "description": "",
        })
    return jobs


# ── foundit ────────────────────────────────────────────────────────────────

def _field(lines: list[str], label: str) -> str:
    low = [l.lower() for l in lines]
    for i, l in enumerate(low):
        if l.startswith(label.lower()):
            rest = lines[i][len(label):].strip(" :")
            return rest or (lines[i + 1] if i + 1 < len(lines) else "")
    return ""


def parse_foundit(html: str, subject: str, email_date: str, message_id: str | None = None) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    lines = [_clean(s) for s in soup.get_text("\n").split("\n") if _clean(s)]
    title = _field(lines, "Job Title:")
    if not title:
        return []
    company = ""
    m = re.search(r"role at (.+?)$", subject or "")
    if m:
        company = m.group(1).strip()
    else:
        low = [l.lower() for l in lines]
        if "at" in low:
            company = lines[low.index("at") + 1].rstrip(".")
    return [{
        "title": title[:200],
        "company": company or "Unknown (foundit invite)",
        "location": _field(lines, "Location:"),
        "experience": _field(lines, "Experience:"),
        "url": _gmail_link(message_id),
        "posted_date": email_date,
        "source": SOURCE["foundit"],
        "comp_if_available": None,
        "description": "Skills required: " + _field(lines, "Skills Required:"),
        "recruiter_invite": True,
    }]


# ── Fetchers ───────────────────────────────────────────────────────────────

def _fetch(board: str, config: dict) -> list[dict]:
    max_emails = (config.get("board_emails") or {}).get("max_emails", 30)
    try:
        service = get_gmail_service()
        if service is None:
            return []
        messages = search_raw_messages(service, QUERIES[board], max_results=max_emails)
    except Exception as e:
        logger.error("%s email: Gmail API error: %s", board, e)
        return []
    jobs, seen = [], set()
    for msg_id, raw in messages:
        try:
            html = extract_html_body(raw)
            if not html:
                continue
            date = get_email_date(raw)
            subject = get_header(raw, "Subject")
            if board == "iimjobs":
                parsed = parse_iimjobs(html, date, msg_id)
            elif board == "indeed":
                parsed = parse_indeed(html, subject, date, msg_id)
            else:
                parsed = parse_foundit(html, subject, date, msg_id)
            for job in parsed:
                key = (job["title"].lower(), job["company"].lower())
                if key not in seen:
                    seen.add(key)
                    jobs.append(job)
        except Exception as e:
            logger.warning("%s email: could not parse message %s: %s", board, msg_id, e)
    logger.info("%s email: %d jobs from %d mail(s)", board, len(jobs), len(messages))
    return jobs


def fetch_iimjobs(config: dict) -> list[dict]:
    return _fetch("iimjobs", config)


def fetch_indeed(config: dict) -> list[dict]:
    return _fetch("indeed", config)


def fetch_foundit(config: dict) -> list[dict]:
    return _fetch("foundit", config)
