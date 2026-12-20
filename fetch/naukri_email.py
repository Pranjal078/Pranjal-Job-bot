"""
fetch/naukri_email.py — Parse Naukri job-alert and recruiter emails from Gmail.

Replaces the old fetch/naukri.py, which called Naukri's internal search API
(against Naukri's terms of use). This module only reads mail Naukri has
already sent to your own inbox, the same way fetch/linkedin_email.py reads
LinkedIn job alerts.

Kinds of mail handled:
  1. Job alerts and "similar jobs" sections: job cards whose links point to
     naukri.com/job-listings-<slug>-<id>, either directly or inside the
     `redirect=` parameter of a dl.naukri.com tracking link.
  2. Recruiter job invites ("✉️ Job | <Title> in <Company> - <Locations>"):
     one job, parsed from the "Posted by ... | <Title> | <Locations> |
     <experience> | <salary>" block. The Gmail message link is the URL.
  3. Recruiter digests ("You have a new job in your inbox!"): jobs linking to
     naukri.com/mnjuser/inbox?...mailId=<id>.
  4. Other recruiter mails whose subject reads like a job: usually one job. If it links to a job listing it
     is parsed like an alert; otherwise the subject becomes the title and the
     Gmail message link is the URL.

Naukri marketing mail (MINIs, Neo, courses, "recruiters viewed your
profile") yields no jobs. ("<Recruiter> from <Company> wants to connect", "Job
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
    "from:naukri.com -from:minis.naukri.com newer_than:8d "
    "-subject:(applied OR application OR OTP OR password OR verify)"
)

_JOB_URL_RE = re.compile(
    r"naukri\.com/job-listings-(?:([a-z0-9\-]+?)-)?(\d{6,15})(?![\d])",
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
            slug, job_id = (m.group(1) or "").lower(), m.group(2)
            path = f"{slug}-{job_id}" if slug else job_id
            return job_id, slug, f"https://www.naukri.com/job-listings-{path}"
        decoded = unquote(candidate)
        if decoded == candidate:
            break
        candidate = decoded
    return None


_INBOX_RE = re.compile(r"naukri\.com/mnjuser/inbox\?[^\s\"'<>]*?\bmailId=(\d{6,15})", re.IGNORECASE)
_INVITE_SUBJECT_RE = re.compile(r"^\W*Job\s*\|\s*(.+?)\s+in\s+(.+?)\s+-\s+(.+)$")
_JOBLIKE_SUBJECT_RE = re.compile(
    r"\b(?:job|jobs|hiring|opening|openings|opportunity|opportunities|position|vacancy|role)\b",
    re.IGNORECASE,
)
_MARKETING_RE = re.compile(
    r"\b(?:bootcamp|course|webinar|neo|minis|paycheck|salary check|profile|recruiters? (?:are )?noticing|"
    r"expressed interest|service progress|subscription)\b",
    re.IGNORECASE,
)


def _inbox_mail_id(href: str) -> str | None:
    candidate = href or ""
    for _ in range(3):
        m = _INBOX_RE.search(candidate)
        if m:
            return m.group(1)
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
        strings = list(anchor.stripped_strings)
        # Newer mails wrap the whole card (title, company, rating, city) in the link.
        title = strings[0] if len(strings) > 1 else anchor.get_text(" ", strip=True)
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
        company = (strings[1] if len(strings) > 1 and not _EXP_RE.search(strings[1]) else "") or next(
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


def _parse_inbox_digest(soup: BeautifulSoup, email_date: str, city_hints: list[str]) -> list[dict]:
    """Recruiter digest: each job card links to mnjuser/inbox?mailId=<id>.

    The mail wraps the whole card in that link and also links the location.
    HTML parsers split nested links, so the card is read by document order:
    the title is the text just before the location link, and experience and
    salary follow it.
    """
    nodes = [n for n in soup.find_all(string=True) if n.strip() and n.parent.name not in ("style", "script", "title")]
    texts = [n.strip() for n in nodes]
    position = {id(n): i for i, n in enumerate(nodes)}
    cards: dict[str, list] = {}
    for anchor in soup.find_all("a", href=True):
        mail_id = _inbox_mail_id(anchor["href"])
        if mail_id:
            cards.setdefault(mail_id, []).append(anchor)
    jobs = []
    for mail_id, anchors in cards.items():
        wrapped = next((a for a in anchors if len(list(a.stripped_strings)) >= 3), None)
        if wrapped is not None:  # parser kept the card inside the link
            strings = [x for x in wrapped.stripped_strings if x.lower() not in _NOISE and x != "₹"]
            title, rest = strings[0], strings[1:]
            location = next((a.get_text(" ", strip=True) for a in anchors
                             if a is not wrapped and a.get_text(strip=True)), "")
        else:
            loc_anchor = next((a for a in anchors if a.get_text(strip=True)), None)
            first = next((n for n in loc_anchor.find_all(string=True) if n.strip()), None) if loc_anchor else None
            if first is None or id(first) not in position:
                continue
            i = position[id(first)]
            location = texts[i]
            before = [t for t in texts[max(0, i - 3):i] if t.lower() not in _NOISE]
            if not before:
                continue
            title, rest = before[-1], [t for t in texts[i + 1:i + 6] if t != "₹"]
        location = location or _find_location(rest, "", city_hints)
        exp = next((x for x in rest if _EXP_RE.search(x)), "")
        salary = next((x for x in rest if _SALARY_RE.search(x) and re.search(r"\d", x)), None)
        jobs.append({
            "title": title[:200],
            "company": "Unknown (recruiter job)",
            "location": location or "Not specified",
            "url": f"https://www.naukri.com/mnjuser/inbox?mailId={mail_id}",
            "posted_date": email_date,
            "source": SOURCE_NAME,
            "comp_if_available": salary,
            "description": " | ".join(x for x in [title, location, exp, salary or ""] if x)[:1500],
        })
    return jobs


def _parse_invite(soup: BeautifulSoup, subject: str, message_id: str | None,
                  email_date: str) -> list[dict]:
    """Recruiter job invite: 'Hiring for X | Posted by Y | Title | Locations | exp | salary'."""
    m = _INVITE_SUBJECT_RE.match(subject or "")
    strings = list(soup.stripped_strings)
    posted = next((i for i, s in enumerate(strings) if s.lower().startswith("posted by")), None)
    invited = "invited to apply" in " ".join(strings[:40]).lower()
    if not message_id or not (m or invited) or (not m and posted is None):
        return []
    hiring = next((s[len("hiring for"):].strip() for s in strings if s.lower().startswith("hiring for")), "")
    title, location, exp, salary = (m.group(1), m.group(3), "", None) if m else ("", "", "", None)
    if posted is not None:
        block = strings[posted + 1:posted + 8]
        if block:
            title = block[0]
        if len(block) > 1:
            location = block[1]
        exp = next((s for s in block if _EXP_RE.search(s)), "")
        salary = next((s for s in block if _SALARY_RE.search(s) and re.search(r"\d", s)), None)
    company = hiring or (m.group(2) if m else "") or (strings[posted][len("posted by"):].strip() if posted is not None else "")
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    jd = text.split("Job description", 1)[-1] if "Job description" in text else text
    return [{
        "title": title[:200],
        "company": company or "Unknown (recruiter mail)",
        "location": location or "Not specified",
        "url": f"https://mail.google.com/mail/u/0/#all/{message_id}",
        "posted_date": email_date,
        "source": SOURCE_NAME,
        "comp_if_available": salary,
        "description": " | ".join(x for x in [exp, jd] if x)[:1500],
        "experience": exp,
        "recruiter_invite": True,
    }]


def _parse_recruiter_mail(raw_bytes: bytes, message_id: str | None, email_date: str,
                          city_hints: list[str]) -> list[dict]:
    """A recruiter mail with no job-listing link: use the subject as the title."""
    subject = get_header(raw_bytes, "Subject")
    if not subject or not message_id:
        return []
    if not _JOBLIKE_SUBJECT_RE.search(subject) or _MARKETING_RE.search(subject):
        return []  # Naukri marketing / profile mail, not a job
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
    subject = get_header(raw_bytes, "Subject") or ""
    jobs = []
    if html:
        soup = BeautifulSoup(html, "lxml")
        # An invite may also carry "similar jobs" cards: keep both.
        jobs = _parse_invite(soup, subject, message_id, email_date)
        jobs += _parse_job_cards(soup, email_date, city_hints)
        if not jobs:
            jobs = _parse_inbox_digest(soup, email_date, city_hints)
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
