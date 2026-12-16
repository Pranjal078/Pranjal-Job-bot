"""
fetch/naukri_email.py — Parse Naukri job-alert and recruiter emails from Gmail.

Replaces the old fetch/naukri.py, which called Naukri's internal search API
(against Naukri's terms of use). This module only reads mail Naukri has
already sent to your own inbox, the same way fetch/linkedin_email.py reads
LinkedIn job alerts.

Two kinds of mail are handled:
  1. Job alerts ("Jobs matching your profile", saved-search alerts): one or
     more job cards, each linking to naukri.com/job-listings-<slug>-<id>.
  2. Recruiter mails ("<Recruiter> from <Company> wants to connect", "Job
     opportunity for ..."): usually one job. If it links to a job listing it
     is parsed like an alert; otherwise the subject becomes the title and the
     Gmail message link is the URL.

Application confirmations ("You applied to ...") are excluded here: those are
logged to the pipeline sheet by applications.py instead.

Setup: Run `python setup_gmail.py` once to authenticate and save token.json.
"""

import logging
import re
from urllib.parse import unquote

from bs4 import BeautifulSoup

from fetch.gmail_auth import (
    extract_html_body,
    extract_text_body,
    get_email_date,
    get_gmail_service,
    get_header,
    search_raw_messages,
)

logger = logging.getLogger(__name__)

SOURCE_NAME = "Naukri (Email Alert)"

# All mail from naukri.com in the last 8 days, minus applications/OTPs/account mail.
NAUKRI_QUERY = (
    "from:naukri.com newer_than:8d "
    "-subject:(applied OR application OR OTP OR password OR verify)"
)

_JOB_URL_RE = re.compile(
    r"naukri\.com/job-listings-([a-z0-9\-]+?)-(\d{6,15})(?![\d])",
    re.IGNORECASE,
)
_EXP_RE = re.compile(r"\b\d{1,2}\s*(?:-|to)\s*\d{1,2}\s*(?:yrs?|years?)\b", re.IGNORECASE)
_SALARY_RE = re.compile(r"(?:lacs?|lakhs?|lpa|p\.?a\.?|₹|inr)", re.IGNORECASE)
_NOISE = {
    "apply", "apply now", "view job", "view details", "view all jobs", "view similar jobs",
    "save", "not interested", "unsubscribe", "know more", "reply", "view & apply",
}
_RECRUITER_COMPANY_RE = re.compile(r"\b(?:from|at)\s+([A-Z][\w&.,' -]{1,60}?)(?:\s+(?:for|has|is|wants|-|–|\|)|$)")

DEFAULT_CITY_HINTS = [
    "Gurugram", "Gurgaon", "Delhi", "New Delhi", "NCR", "Noida",
    "Bengaluru", "Bangalore", "Remote", "Hybrid", "Mumbai", "Hyderabad",
    "Pune", "Chennai", "Kolkata",
]


def _canonical_job(href: str) -> tuple[str, str, str] | None:
    """Return (job_id, slug, canonical_url) for a Naukri job link (also inside redirects)."""
    candidate = href or ""
    for _ in range(3):  # tracking links may URL-encode the target once or twice
        m = _JOB_URL_RE.search(candidate)
        if m:
            slug, job_id = m.group(1).lower(), m.group(2)
            return job_id, slug, f"https://www.naukri.com/job-listings-{slug}-{job_id}"
        decoded = unquote(candidate)
        if decoded == candidate:
            break
        candidate = decoded
    return None


def _find_location(segments: list[str], slug: str, city_hints: list[str]) -> str:
    for seg in segments:
        low = seg.lower()
        if any(h.lower() in low for h in city_hints) and len(seg) <= 120:
            return seg
    slug_words = slug.replace("-", " ")
    found = [h for h in city_hints if re.search(r"\b" + re.escape(h.lower()) + r"\b", slug_words)]
    return ", ".join(found)


def _card_for(anchor, job_id: str):
    """Walk up from the anchor to the largest element that only links to this one job."""
    card = anchor
    for parent in anchor.parents:
        if parent.name in ("body", "html", "[document]"):
            break
        ids = set()
        for a in parent.find_all("a", href=True):
            parsed = _canonical_job(a["href"])
            if parsed:
                ids.add(parsed[0])
        if ids - {job_id}:
            break
        card = parent
    return card


def _parse_job_cards(soup: BeautifulSoup, email_date: str, city_hints: list[str]) -> list[dict]:
    jobs = []
    seen: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        parsed = _canonical_job(anchor["href"])
        if not parsed:
            continue
        job_id, slug, url = parsed
        title = anchor.get_text(" ", strip=True)
        if job_id in seen:
            continue
        if not title or len(title) < 3 or title.lower() in _NOISE:
            # The first link to a job may be a logo or button; wait for the titled link.
            continue
        seen.add(job_id)

        card = _card_for(anchor, job_id)
        segments = [s for s in card.stripped_strings if s and s != title and s.lower() not in _NOISE]

        exp = next((s for s in segments if _EXP_RE.search(s)), "")
        if not exp:
            m = re.search(r"(\d{1,2})-to-(\d{1,2})-years?", slug)
            if m:
                exp = f"{m.group(1)}-{m.group(2)} Yrs"
                segments.append(exp)  # so the experience filter sees it
        salary = next((s for s in segments if _SALARY_RE.search(s) and re.search(r"\d", s)), None)
        location = _find_location(segments, slug, city_hints)
        company = next(
            (s for s in segments if s not in (exp, salary, location) and not _EXP_RE.search(s)
             and len(s) <= 80 and not re.fullmatch(r"[\d.\s★*()|,-]+(?:reviews?)?", s, re.IGNORECASE)),
            "",
        )

        jobs.append({
            "title": title[:200],
            "company": company or "Unknown",
            "location": location or "Not specified",
            "url": url,
            "posted_date": email_date,
            "source": SOURCE_NAME,
            "comp_if_available": salary if salary and "not disclosed" not in salary.lower() else None,
            "description": " | ".join(segments)[:1500],
        })
    return jobs


def _parse_recruiter_mail(raw_bytes: bytes, message_id: str | None, email_date: str,
                          city_hints: list[str]) -> list[dict]:
    """A recruiter mail with no job-listing link: use the subject as the title."""
    subject = get_header(raw_bytes, "Subject")
    if not subject or not message_id:
        return []
    body = extract_text_body(raw_bytes)
    if not body:
        html = extract_html_body(raw_bytes)
        body = BeautifulSoup(html, "lxml").get_text(" ", strip=True) if html else ""
    body = re.sub(r"\s+", " ", body)

    m = _RECRUITER_COMPANY_RE.search(subject)
    company = m.group(1).strip(" .,-") if m else ""
    location = ""
    for h in city_hints:
        if re.search(r"\b" + re.escape(h.lower()) + r"\b", f"{subject} {body}".lower()):
            location = h
            break

    return [{
        "title": subject[:200],
        "company": company or "Unknown (recruiter mail)",
        "location": location or "Not specified",
        "url": f"https://mail.google.com/mail/u/0/#all/{message_id}",
        "posted_date": email_date,
        "source": SOURCE_NAME,
        "comp_if_available": None,
        "description": body[:1500],
    }]


def _parse_naukri_email(raw_bytes: bytes, message_id: str | None = None,
                        city_hints: list[str] | None = None) -> list[dict]:
    """Parse one Naukri email (alert or recruiter) into normalized job dicts."""
    city_hints = city_hints or DEFAULT_CITY_HINTS
    email_date = get_email_date(raw_bytes)
    html = extract_html_body(raw_bytes)
    jobs = []
    if html:
        jobs = _parse_job_cards(BeautifulSoup(html, "lxml"), email_date, city_hints)
    if not jobs:
        jobs = _parse_recruiter_mail(raw_bytes, message_id, email_date, city_hints)
    logger.debug("Parsed %d jobs from Naukri email %s", len(jobs), message_id or "")
    return jobs


def fetch(config: dict) -> list[dict]:
    """Fetch Naukri job listings by parsing Naukri alert and recruiter emails in Gmail."""
    logger.info("Fetching from Naukri job-alert / recruiter emails...")
    city_hints = list(dict.fromkeys(DEFAULT_CITY_HINTS + config.get("filters", {}).get("locations", [])))
    max_emails = config.get("naukri_email", {}).get("max_emails", 30)

    try:
        service = get_gmail_service()
        if service is None:
            return []
        messages = search_raw_messages(service, NAUKRI_QUERY, max_results=max_emails)
    except Exception as e:
        logger.error("Naukri email: Gmail API error: %s", e)
        return []

    jobs: list[dict] = []
    seen_urls: set[str] = set()
    for msg_id, raw in messages:
        try:
            for job in _parse_naukri_email(raw, message_id=msg_id, city_hints=city_hints):
                if job["url"] not in seen_urls:
                    seen_urls.add(job["url"])
                    jobs.append(job)
        except Exception as e:
            logger.warning("Naukri email: could not parse message %s: %s", msg_id, e)

    logger.info("Naukri email: %d job listings extracted from %d email(s)", len(jobs), len(messages))
    return jobs
