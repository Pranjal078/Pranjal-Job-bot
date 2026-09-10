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


def _parse_posted_date(date_str: str) -> datetime | None:
    """Parse an ISO 8601 or other date string into a timezone-aware datetime."""
    if not date_str:
        return None
    try:
        dt = dateparser.parse(date_str)
        if dt and dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _matches_keyword(title: str, keywords: list[str]) -> bool:
    """Case-insensitive substring check — title must contain at least one keyword."""
    title_lower = title.lower()
    return any(kw.lower() in title_lower for kw in keywords)


def _matches_excluded(title: str, excluded: list[str]) -> bool:
    """Return True if title contains any excluded keyword."""
    title_lower = title.lower()
    return any(exc.lower() in title_lower for exc in excluded)


def _matches_location(location: str, target_locations: list[str]) -> bool:
    """
    Case-insensitive substring match against any target location term.
    'Remote' in location OR location matches an India/Germany term.
    """
    loc_lower = location.lower()
    return any(tl.lower() in loc_lower for tl in target_locations)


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


def _check_experience(title: str, text: str, target_years: int = 3) -> bool:
    """
    Check if role satisfies target experience requirement (~3 years experience).
    Excludes 0-1 yr / intern / graduate trainee roles AND 8+ yr executive roles.
    """
    import re
    combined = f"{title} {text}".lower()

    # Reject 0-1 year, entry-level, intern, or fresher explicit statements
    reject_entry = [
        r"\b0\s*-\s*1\s*(?:year|yr)",
        r"\b0\s*to\s*1\s*(?:year|yr)",
        r"\bno\s+experience\b",
        r"\bentry\s+level\b",
        r"\b0\s*(?:year|yr)s?\s+exp",
        r"\bintern\b",
        r"\binternship\b",
        r"\bfresher\b",
        r"\bstudent\b",
        r"\bgraduate\s+program\b",
        r"\btraining\s+program\b",
    ]
    for pat in reject_entry:
        if re.search(pat, combined):
            return False

    # Reject 8+ years, 10+ years, 12+ years executive requirements (overly senior for 3 yrs exp)
    reject_senior = [
        r"\b(?:8|9|10|12|15)\s*\+\s*(?:year|yr)",
        r"\b(?:8|9|10|12|15)\s*to\s*\d+\s*(?:year|yr)",
        r"\b(?:8|9|10|12|15)\s*-\s*\d+\s*(?:year|yr)",
        r"\bminimum\s+(?:8|9|10|12|15)\s+years\b",
        r"\bat\s+least\s+(?:8|9|10|12|15)\s+years\b",
    ]
    for pat in reject_senior:
        if re.search(pat, combined):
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
      - 3 YOE
      - Business Analyst, Product Analyst, Analytics Consultant, FinOps Analyst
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
        "management consultant",
        "strategy consultant",
        "senior consultant",
        "associate consultant",
        "strategy & operations",
        "strategy and operations",
    ]
    tier2_titles = [
        "data analyst",
        "operations analyst",
        "strategy analyst",
        "consultant",
        "decision analytics",
    ]
    if any(t in title for t in tier1_titles):
        score += 35.0
    elif any(t in title for t in tier2_titles):
        score += 20.0
    elif "analyst" in title or "consultant" in title:
        score += 10.0

    # 2. Seniority & Experience Fit (~3 YOE target) (Max 25 pts)
    yoe_2_4 = re.search(r"\b(?:2|3|4)\s*(?:-|to|\+)?\s*(?:years?|yrs?)\b", combined)
    title_mid = re.search(r"\b(?:ii|2|associate|senior analyst|lead analyst|senior consultant|consultant ii)\b", title)
    yoe_senior = re.search(r"\b(?:5|6|7|8|9|10)\s*(?:-|to|\+)?\s*(?:years?|yrs?)\b", combined)
    yoe_entry = re.search(r"\b(?:0|1)\s*(?:-|to|\+)?\s*(?:years?|yrs?)\b", combined)

    if yoe_2_4 or title_mid:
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
        "consulting", "consultant", "consultancy", "advisory", "strategy",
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
    visa_keywords = filters.get("visa_keywords", [])
    max_age_days = filters.get("max_age_days", 7)
    target_exp_years = filters.get("target_experience_years", 3)
    comp_floor_lpa = filters.get("comp_floor_lpa")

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

        # 3. Experience filter (~3 years experience)
        desc = job.get("description", "")
        if not _check_experience(title, desc, target_years=target_exp_years):
            stats["experience_miss"] += 1
            continue

        # 4. Location filter (if configured)
        location = (job.get("location") or "").strip()
        if target_locations and not _matches_location(location, target_locations):
            stats["location_miss"] += 1
            continue

        # 5. Age filter
        posted_str = job.get("posted_date", "")
        posted_dt = _parse_posted_date(posted_str)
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

        # 8. Annotations (comp flagging & visa sponsorship tagging)
        comp_str = job.get("comp_if_available")
        comp_lpa = _parse_comp_inr_lpa(comp_str)
        job = dict(job)  # shallow copy to avoid mutating original
        job["url_hash"] = h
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
