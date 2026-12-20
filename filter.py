"""
filter.py — Filter and deduplicate job listings based on config.yaml rules.

Filtering pipeline (in order):
  1. Title keyword match     — must contain at least one keyword
  2. Exclude title check     — discard if contains any excluded keyword
  3. Location filter         — must match at least one target location
  4. Age filter              — must be posted within max_age_days
  5. Dedup check             — skip if URL hash is already in the DB
  6. Comp flag               — mark (not exclude) if comp meets floor
"""

import hashlib
import logging
import re

from experience import band_label, job_band
from experience import classify as classify_band
from experience import settings as exp_settings
from locations import configured_weights, location_weight
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse
from dateutil import parser as dateparser

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def url_hash(url: str) -> str:
    """SHA-256 hash of a URL (first 16 bytes as hex = 32 chars). Used as dedup key."""
    return hashlib.sha256(url.strip().lower().encode()).hexdigest()[:32]


def parse_job_date(date_val: str | int | float | None, now: datetime | None = None) -> datetime | None:
    """
    Parse a date value (ISO string, epoch timestamp, RFC 2822, or relative string)
    into a timezone-aware UTC datetime.
    Returns None if unparseable or empty.
    """
    if date_val is None:
        return None

    if now is None:
        now = datetime.now(timezone.utc)

    # 1. Numeric timestamp (seconds or milliseconds)
    if isinstance(date_val, (int, float)):
        ts = float(date_val)
        if ts > 1e11:  # milliseconds
            return datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
        return datetime.fromtimestamp(ts, tz=timezone.utc)

    s = str(date_val).strip()
    if not s:
        return None

    # Check if string is integer epoch
    if s.isdigit():
        ts = float(s)
        if ts > 1e11:
            return datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
        return datetime.fromtimestamp(ts, tz=timezone.utc)

    s_lower = s.lower()

    # 2. Relative date patterns (Workday, Indeed, job boards)
    if any(term in s_lower for term in ("today", "just posted", "posted today", "0 days ago", "hours ago", "hour ago", "mins ago", "min ago", "minutes ago", "seconds ago")):
        return now

    if any(term in s_lower for term in ("yesterday", "posted yesterday", "1 day ago", "posted 1 day ago")):
        return now - timedelta(days=1)

    # 30+ days ago / 30+ days
    if "30+" in s_lower and "day" in s_lower:
        return now - timedelta(days=35)

    # "posted X+ days ago"
    m_plus_days = re.search(r"(?:posted\s+)?(\d+)\s*\+\s*days?", s_lower)
    if m_plus_days:
        return now - timedelta(days=int(m_plus_days.group(1)) + 5)

    # "posted X days ago" / "X days ago"
    m_days = re.search(r"(?:posted\s+)?(\d+)\s+days?(?:\s+ago)?", s_lower)
    if m_days:
        return now - timedelta(days=int(m_days.group(1)))

    # "posted X weeks ago" / "X weeks ago"
    m_weeks = re.search(r"(?:posted\s+)?(\d+)\s+weeks?(?:\s+ago)?", s_lower)
    if m_weeks:
        return now - timedelta(days=int(m_weeks.group(1)) * 7)

    # "posted X months ago" / "X months ago" / "1 month ago"
    m_months = re.search(r"(?:posted\s+)?(\d+)\s+months?(?:\s+ago)?", s_lower)
    if m_months:
        return now - timedelta(days=int(m_months.group(1)) * 30)

    # 3. Standard date parser (ISO 8601, RFC 2822, etc.)
    try:
        dt = dateparser.parse(s)
        if dt:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
    except Exception:
        pass

    return None


def _parse_posted_date(date_str: str) -> datetime | None:
    """Parse an ISO 8601 or relative date string into a timezone-aware datetime."""
    return parse_job_date(date_str)


def _matches_keyword(title: str, keywords: list[str]) -> bool:
    """Case-insensitive substring check — title must contain at least one keyword."""
    title_lower = title.lower()
    return any(kw.lower() in title_lower for kw in keywords)


def _matches_excluded(title: str, excluded: list[str]) -> bool:
    """
    Return True if title contains any excluded keyword as a discrete word or phrase.
    Uses regex word boundaries to prevent substring collisions (e.g. 'vp' matching 'development').
    """
    if not excluded:
        return False
    title_lower = title.lower()
    for exc in excluded:
        exc_clean = exc.strip().lower()
        if not exc_clean:
            continue
        pattern = r"\b" + re.escape(exc_clean) + r"\b"
        if re.search(pattern, title_lower):
            return True
    return False


def _matches_location(location: str, target_locations: list[str],
                      remote_countries: list[str] | None = None) -> bool:
    """
    Case-insensitive substring match against any target location term.

    If `remote_countries` is given, a remote listing also passes when its
    location names one of those countries (e.g. "Remote, India"), while a
    remote listing elsewhere ("Remote - US") or a bare "Remote" does not.
    """
    loc_lower = location.lower()
    if any(tl.lower() in loc_lower for tl in target_locations):
        return True
    if remote_countries and re.search(r"\b(?:remote|work from home|wfh)\b", loc_lower):
        return any(re.search(r"\b" + re.escape(c.lower()) + r"\b", loc_lower) for c in remote_countries)
    return False


def experience_range(filters: dict) -> tuple[int, int]:
    """
    Return the (min, max) years band from the filters config.

    Uses experience_min_years / experience_max_years when set; otherwise
    falls back to target_experience_years ± 1 (the original ~3 YOE behaviour).
    """
    target = filters.get("target_experience_years", 3)
    lo = filters.get("experience_min_years", target - 1)
    hi = filters.get("experience_max_years", target + 1)
    return int(lo), int(hi)


def _parse_comp_inr_lpa(comp_str: str | None) -> float | None:
    """
    Attempt to parse a compensation string into approximate INR LPA value.
    Supports: USD/yr annual figures (converts at 1 USD ≈ 83 INR).
    Returns None if unparseable or unknown currency.
    """
    if not comp_str:
        return None
    import re
    # Extract numbers from the string
    numbers = re.findall(r"[\d,]+", comp_str.replace(",", ""))
    if not numbers:
        return None
    # Take the first number as base
    try:
        amount = float(numbers[0])
    except ValueError:
        return None

    comp_lower = comp_str.lower()

    # USD annual
    if "usd" in comp_lower or "$" in comp_str:
        # Convert: 1 USD/yr = 83 INR / 100,000 LPA ≈ 0.000830 LPA
        return (amount * 83) / 100_000

    # INR (already in rupees — assume annual)
    if "inr" in comp_lower or "₹" in comp_str or "lpa" in comp_lower:
        if "lpa" in comp_lower or "lakh" in comp_lower:
            return amount  # already in LPA
        # Assume raw INR annual
        return amount / 100_000

    # EUR annual (1 EUR ≈ 90 INR)
    if "eur" in comp_lower or "€" in comp_str:
        return (amount * 90) / 100_000

    return None


_YRS = r"(?:years?|yrs?)"
_EXP_RANGE_RE = re.compile(r"\b(\d{1,2})\s*(?:-|–|to)\s*(\d{1,2})\s*\+?\s*" + _YRS + r"\b")
_EXP_PLUS_RE = re.compile(r"\b(\d{1,2})\s*\+\s*" + _YRS + r"\b")
_EXP_MIN_RE = re.compile(r"\b(?:minimum|min\.?|at least)\s+(?:of\s+)?(\d{1,2})\s*\+?\s*" + _YRS + r"\b")


def _check_experience(title: str, text: str, target_years: int = 3,
                      min_years: int | None = None, max_years: int | None = None) -> bool:
    """
    Check if a role fits the candidate's experience band.

    The band is [min_years, max_years]; if not given it defaults to
    [target_years - 1, target_years + 1]. Filters out:
      - Requirements whose minimum is above the band (e.g. "6+ years", "7-10 years", "minimum 8 years")
      - Ranges capped below the band (e.g. "0-1 years" for a 2-5 band)
      - Explicit junior/entry-level cues: 0-1 / 0-2 years, fresher, intern, trainee
      - Senior leadership title cues: Lead, Principal, Architect, Manager, Director, VP, Partner, Staff
    """
    if min_years is None:
        min_years = target_years - 1
    if max_years is None:
        max_years = target_years + 1

    combined = f"{title} {text}".lower()

    # 1. Reject Junior / Entry-level in title or text
    reject_entry = [
        r"\b0\s*-\s*1\s*(?:years?|yrs?)\b",
        r"\b0\s*to\s*1\s*(?:years?|yrs?)\b",
        r"\b0\s*-\s*2\s*(?:years?|yrs?)\b",
        r"\bno\s+experience\s+(?:required|needed)\b",
        r"\bentry\s+level\b",
        r"\bintern\b",
        r"\binternship\b",
        r"\bfresher\b",
        r"\bgraduate\s+(?:trainee|program)\b",
        r"\bmanagement\s+trainee\b",
        r"\btraining\s+program\b",
        r"\bcampus\s+hire\b",
        r"\bstudent\b",
    ]
    for pat in reject_entry:
        if re.search(pat, combined):
            return False

    # 2. Reject requirements outside the experience band
    for m in _EXP_RANGE_RE.finditer(combined):
        low, high = int(m.group(1)), int(m.group(2))
        if low > high:
            continue
        if low > max_years or high < min_years:
            return False
    for pat in (_EXP_PLUS_RE, _EXP_MIN_RE):
        for m in pat.finditer(combined):
            if int(m.group(1)) > max_years:
                return False

    # 3. Reject Senior Leadership Title Cues
    title_lower = title.lower()
    reject_title_cues = [
        r"\blead\b",
        r"\bprincipal\b",
        r"\barchitect\b",
        r"\bmanager\b",
        r"\bdirector\b",
        r"\bvp\b",
        r"\bvice president\b",
        r"\bavp\b",
        r"\bpartner\b",
        r"\bhead of\b",
        r"\bchief\b",
        r"\bstaff\b",
    ]
    for pat in reject_title_cues:
        if re.search(pat, title_lower):
            # Allow "Assistant Manager" (common in Indian analytics for ~3-5 YOE)
            if pat == r"\bmanager\b" and "assistant manager" in title_lower and not any(s in title_lower for s in ("senior assistant manager", "general manager")):
                continue
            return False

    return True


def tag_visa_sponsorship(job: dict, visa_keywords: list[str], body_text: str = "") -> tuple[bool, str | None]:
    """
    Check if title, location, description, or page body text mentions visa sponsorship or relocation.
    Returns (is_flagged, matched_term).
    """
    if not visa_keywords:
        return False, None

    combined_text = (
        f"{job.get('title', '')} {job.get('location', '')} {job.get('description', '')} {body_text}"
    ).lower()

    for kw in visa_keywords:
        if kw.lower() in combined_text:
            return True, kw

    return False, None


CLOSED_INDICATORS = [
    "no longer accepting applications",
    "position filled",
    "job expired",
    "job is no longer available",
    "this position has been closed",
    "job listing has expired",
    "page not found",
    "404 - ",
    "404 not found",
    "job is inactive",
    "this vacancy is closed",
    "not currently accepting applications",
    "posting has expired",
    "requisition has been closed",
    "opening is closed",
    "no longer active",
]


def _is_generic_landing_redirect(original_url: str, final_url: str) -> bool:
    """
    Detect if a specific job posting URL was redirected to a generic career landing or search page.
    """
    if not original_url or not final_url:
        return False

    orig_p = urlparse(original_url)
    final_p = urlparse(final_url)

    orig_path = orig_p.path.rstrip("/").lower()
    final_path = final_p.path.rstrip("/").lower()

    if orig_path == final_path:
        return False

    generic_paths = {
        "",
        "/",
        "/careers",
        "/jobs",
        "/search",
        "/search-results",
        "/en-us/careers",
        "/en-us/jobs",
        "/en/careers",
        "/en/jobs",
        "/career-opportunities",
    }

    if final_path in generic_paths:
        return True

    job_indicators = ["/job/", "/jobs/", "/requisition", "/view/", "/posting/", "/apply/", "/p/"]
    if any(ind in orig_path for ind in job_indicators):
        if final_path in ("", "/") or final_path.endswith("/careers") or final_path.endswith("/jobs") or final_path.endswith("/search"):
            return True

    return False


def check_url_live_and_body(url: str, timeout: int = 6) -> tuple[bool, str]:
    """
    Perform a lightweight HEAD/GET request to verify if listing is still active.
    Returns (is_live, body_sample_text).
    """
    import requests
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    try:
        resp = requests.head(url, headers=headers, allow_redirects=True, timeout=timeout)
        # Reject 4xx (except 405 Method Not Allowed which we test via GET) and 5xx
        if resp.status_code >= 400 and resp.status_code != 405:
            return False, ""

        if _is_generic_landing_redirect(url, resp.url):
            return False, ""

        resp = requests.get(url, headers=headers, allow_redirects=True, timeout=timeout)
        if resp.status_code >= 400:
            return False, ""

        if _is_generic_landing_redirect(url, resp.url):
            return False, ""

        body_sample = ""
        if "html" in resp.headers.get("content-type", "").lower():
            body_sample = resp.text[:30000].lower()
            if any(indicator in body_sample for indicator in CLOSED_INDICATORS):
                return False, ""

        return True, body_sample
    except Exception as e:
        logger.debug("Live URL check for %s: %s (failing open)", url, e)
        return True, ""


def is_url_live(url: str, timeout: int = 6) -> bool:
    """Convenience wrapper for backward compatibility in tests."""
    is_live, _ = check_url_live_and_body(url, timeout=timeout)
    return is_live


def score_relevance(job: dict, config: dict) -> float:
    """
    Score a job listing (0-100) based on user profile fit:
      - Configured experience band (default 2-4 YOE; config.yaml sets 2-5)
      - Business Analyst, AI Consultant, Product Analyst, Analytics Consultant, FinOps Analyst
      - Banking / FinOps / Consulting background
      - Target companies list (company_targets)
      - ₹10 LPA+ comp floor
    """
    title = (job.get("title") or "").lower()
    desc = (job.get("description") or "").lower()
    company = (job.get("company") or "").lower()
    source = (job.get("source") or "").lower()
    combined = f"{title} {desc}"

    score = 0.0

    # 1. Title Closeness (Max 35 pts)
    tier1_titles = [
        "business analyst",
        "product analyst",
        "analytics consultant",
        "finops analyst",
        "technical consultant",
        "technology consultant",
        "tech consultant",
        "solutions consultant",
        "technical solutions consultant",
        "implementation consultant",
        "data consultant",
        "bi consultant",
        "business intelligence consultant",
        "ai consultant",
        "genai consultant",
        "gen ai consultant",
        "ai solutions analyst",
        "ai business analyst",
    ]
    tier2_titles = [
        "data analyst",
        "operations analyst",
        "it consultant",
        "cloud consultant",
        "decision analytics",
    ]
    if any(t in title for t in tier1_titles):
        score += 35.0
    elif any(t in title for t in tier2_titles):
        score += 20.0
    elif "analyst" in title or "consultant" in title:
        score += 10.0

    # 2. Seniority & Experience Fit (configured band, default 2-4 YOE) (Max 25 pts)
    min_y, max_y = experience_range(config.get("filters", {}))
    in_band = "|".join(str(y) for y in range(max(min_y, 0), max_y + 1)) or "3"
    above_band = "|".join(str(y) for y in range(max_y + 1, 16))
    below_band = "|".join(str(y) for y in range(0, max(min_y, 0))) or "0"
    yoe_in_band = re.search(r"\b(?:" + in_band + r")\s*(?:-|to|\+)?\s*(?:years?|yrs?)\b", combined)
    title_mid = re.search(r"\b(?:ii|2|associate|senior analyst|consultant ii)\b", title)
    yoe_senior = re.search(r"\b(?:" + above_band + r")\s*(?:-|to|\+)?\s*(?:years?|yrs?)\b", combined)
    yoe_entry = re.search(r"\b(?:" + below_band + r")\s*(?:-|to|\+)?\s*(?:years?|yrs?)\b", combined)

    if yoe_in_band or title_mid:
        score += 25.0
    elif yoe_senior or yoe_entry:
        score += 5.0
    else:
        # Standard unmentioned experience listing
        score += 15.0

    # 3. Target Company Match (Max 25 pts)
    target_names = []
    for ct in config.get("company_targets", []):
        if isinstance(ct, dict) and ct.get("enabled", True):
            name = ct.get("name", "").lower()
            if name:
                target_names.append(name)

    top_firms = [
        "wells fargo", "american express", "amex", "jpmorgan", "chase", "mastercard",
        "citi", "citibank", "barclays", "deutsche bank", "visa", "paypal", "walmart",
        "target", "fractal", "tiger analytics", "genpact", "wns", "freshworks",
        "phonepe", "razorpay", "swiggy", "goldman sachs", "hsbc", "morgan stanley",
        "mckinsey", "bain", "bcg", "deloitte", "pwc", "ey", "kpmg", "accenture",
        "oliver wyman", "booz allen", "roland berger", "kearney", "at kearney",
        "alvarez & marsal", "alvarez and marsal", "fti consulting", "slalom",
        "protiviti", "publicis sapient", "capgemini"
    ]
    all_targets = set(target_names + top_firms)

    if any(t in company or t in source for t in all_targets) or source.endswith("careers"):
        score += 25.0
    else:
        score += 10.0

    # 4. Domain & Comp Fit (Max 15 pts)
    domain_keywords = [
        "banking", "fintech", "payments", "finops", "financial services",
        "technical consulting", "technology consulting", "solutions", "implementation",
        "analytics", "data", "cloud", "bi", "sql", "python",
        "wealth", "capital markets", "credit card", "cards",
        "fraud", "risk", "investment", "treasury", "compliance", "bfsi"
    ]
    if any(k in combined for k in domain_keywords):
        score += 10.0

    if job.get("comp_flagged"):
        score += 5.0

    return min(100.0, score)


# ─────────────────────────────────────────────────────────────────────────────
# Main filter function
# ─────────────────────────────────────────────────────────────────────────────

def apply_filters(jobs: list[dict], config: dict, seen_hashes: set[str], check_live_urls: bool | None = None) -> list[dict]:
    """
    Filter a list of normalized job dicts according to config.yaml rules.

    Args:
        jobs:            Raw list of job dicts from fetch modules.
        config:          Full parsed config.yaml dict.
        seen_hashes:     Set of URL hashes already stored in the DB (for dedup).
        check_live_urls: Whether to verify live URL availability right before return.

    Returns:
        Filtered list of job dicts, annotated with:
        - `comp_flagged: True` if comp >= floor.
        - `visa_flagged: True` if visa/relocation keywords matched.
        - `relevance_score: float` (0-100) profile fit score.
        - `highlighted: True` if relevance_score >= 60.
    """
    filters = config.get("filters", {})
    if check_live_urls is None:
        check_live_urls = filters.get("check_live_urls", False)
    title_keywords = filters.get("title_keywords", [])
    exclude_keywords = filters.get("exclude_title_keywords", [])
    target_locations = filters.get("locations", [])
    remote_countries = filters.get("remote_countries", [])
    visa_keywords = filters.get("visa_keywords", [])
    max_age_days = filters.get("max_age_days", 7)
    target_exp_years = filters.get("target_experience_years", 3)
    exp_min, exp_max = experience_range(filters)
    comp_floor_lpa = filters.get("comp_floor_lpa")
    exp_rule = exp_settings(config) if config.get("experience") else None
    loc_weights = config.get("_location_weights") or configured_weights(config)
    loc_pinned = (config.get("location_priority") or {}).get("pinned", "Bengaluru")

    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)

    passed = []
    stats = {
        "total": len(jobs),
        "no_title": 0,
        "no_url": 0,
        "keyword_miss": 0,
        "excluded_title": 0,
        "location_miss": 0,
        "experience_miss": 0,
        "too_old": 0,
        "duplicate": 0,
        "expired_url": 0,
        "passed": 0,
    }

    for job in jobs:
        title = (job.get("title") or "").strip()
        url = (job.get("url") or "").strip()

        # Must have title and URL
        if not title:
            stats["no_title"] += 1
            continue
        if not url:
            stats["no_url"] += 1
            continue

        # 1. Title keyword match
        if title_keywords and not _matches_keyword(title, title_keywords):
            stats["keyword_miss"] += 1
            continue

        # 2. Excluded title check
        if exclude_keywords and _matches_excluded(title, exclude_keywords):
            stats["excluded_title"] += 1
            continue

        # 3. Experience filter. With an `experience:` block in config the band rule from
        #    experience.py decides (core / stretch / unknown pass, drop fails); the title
        #    cue checks (intern, lead, director, ...) always apply.
        desc = job.get("description", "")
        if exp_rule is not None:
            band = job_band(job)
            bucket = classify_band(band, exp_rule)
            if bucket == "drop" or not _check_experience(title, "", min_years=0, max_years=99):
                stats["experience_miss"] += 1
                continue
        elif not _check_experience(title, desc, target_years=target_exp_years, min_years=exp_min, max_years=exp_max):
            stats["experience_miss"] += 1
            continue

        # 4. Location filter (if configured)
        location = (job.get("location") or "").strip()
        if target_locations and not _matches_location(location, target_locations, remote_countries):
            stats["location_miss"] += 1
            continue

        # 5. Age filter
        posted_str = job.get("posted_date", "")
        posted_dt = parse_job_date(posted_str)
        if posted_dt is None and desc:
            # Check description for relative date strings like "posted 30+ days ago"
            m_rel = re.search(r"(?:posted\s+)?(\d+\+?\s*(?:days?|weeks?|months?)\s+ago|yesterday|today)", desc, re.IGNORECASE)
            if m_rel:
                posted_dt = parse_job_date(m_rel.group(0))

        if posted_dt and posted_dt < cutoff:
            stats["too_old"] += 1
            continue

        # 6. Dedup check
        h = url_hash(url)
        if h in seen_hashes:
            stats["duplicate"] += 1
            continue

        # 7. Freshness / Live URL Availability Check & Body Text Fetch
        body_text = ""
        if check_live_urls:
            is_live, body_text = check_url_live_and_body(url)
            if not is_live:
                stats["expired_url"] += 1
                continue

            # Secondary checks on live page body text
            if body_text:
                # Experience check on live page body (legacy band rule only; the
                # experience.py rule reads the job's own band, not page boilerplate)
                if exp_rule is None and not _check_experience(title, body_text, target_years=target_exp_years, min_years=exp_min, max_years=exp_max):
                    stats["experience_miss"] += 1
                    continue

                # Age / Freshness check on live page body
                if any(old_pat in body_text for old_pat in (
                    "posted 30+ days ago", "30+ days ago", "posted 60+ days ago", "posted 90+ days ago"
                )):
                    stats["too_old"] += 1
                    continue

        # 8. Annotations (comp flagging & visa sponsorship tagging)
        comp_str = job.get("comp_if_available")
        comp_lpa = _parse_comp_inr_lpa(comp_str)
        job = dict(job)  # shallow copy to avoid mutating original
        job["url_hash"] = h
        if exp_rule is not None:
            job["exp_band"] = band_label(band)
            job["exp_bucket"] = bucket
        weight, city = location_weight(location, loc_weights, loc_pinned)
        job["location_weight"] = weight
        job["city"] = city
        job["comp_flagged"] = bool(
            comp_floor_lpa and comp_lpa is not None and comp_lpa >= comp_floor_lpa
        )

        is_visa, visa_term = tag_visa_sponsorship(job, visa_keywords, body_text=body_text)
        job["visa_flagged"] = is_visa
        if is_visa:
            job["visa_matched_term"] = visa_term

        # 9. Relevance Scoring & Highlighting
        score = score_relevance(job, config)
        job["relevance_score"] = score
        job["highlighted"] = bool(score >= 60.0)

        stats["passed"] += 1
        passed.append(job)

    # Sort passed listings descending by relevance score
    passed.sort(key=lambda j: j.get("relevance_score", 0.0), reverse=True)

    logger.info(
        "Filter results: %d total → %d passed | "
        "keyword_miss=%d, excluded=%d, location_miss=%d, exp_miss=%d, too_old=%d, duplicate=%d, expired_url=%d, no_title=%d, no_url=%d",
        stats["total"], stats["passed"],
        stats["keyword_miss"], stats["excluded_title"], stats["location_miss"], stats["experience_miss"],
        stats["too_old"], stats["duplicate"], stats["expired_url"], stats["no_title"], stats["no_url"],
    )
    return passed
