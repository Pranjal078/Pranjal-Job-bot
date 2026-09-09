"""
fetch/indeed.py — Fetch job listings from Indeed India via public RSS feeds.

URL format:
    https://in.indeed.com/rss?q={query}&l=India&sort=date

No login or API credentials required.
"""

import html
import logging
import re
from datetime import datetime, timezone
from urllib.parse import quote_plus

import feedparser
import requests
from dateutil import parser as dateparser

logger = logging.getLogger(__name__)

INDEED_BASE_RSS = "https://in.indeed.com/rss"
DEFAULT_QUERIES = [
    "Business Analyst",
    "Product Analyst",
    "Analytics Consultant",
    "Data Analyst",
]
REQUEST_TIMEOUT = 12
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def _clean_text(raw_html: str) -> str:
    """Strip HTML tags and unescape HTML entities."""
    clean = re.sub(r"<[^>]+>", " ", raw_html or "")
    return html.unescape(clean).strip()


def _parse_indeed_title(raw_title: str) -> tuple[str, str]:
    """
    Indeed RSS titles often follow the pattern: 'Job Title - Company Name - Location'
    or simply 'Job Title'.
    Returns (title, company).
    """
    parts = raw_title.split(" - ")
    if len(parts) >= 3:
        title = parts[0].strip()
        company = parts[1].strip()
        return title, company
    elif len(parts) == 2:
        return parts[0].strip(), parts[1].strip()
    return raw_title.strip(), "Unknown"


def fetch(config: dict) -> list[dict]:
    """
    Fetch recent jobs from Indeed India public RSS feed.

    Args:
        config: Parsed config.yaml dict.

    Returns:
        List of normalized job dicts.
    """
    queries = config.get("filters", {}).get("title_keywords", DEFAULT_QUERIES)
    # Pick top relevant keywords to avoid excessive HTTP requests
    target_queries = [q for q in queries if q.lower() not in ("analyst", "consultant")][:4]
    if not target_queries:
        target_queries = DEFAULT_QUERIES

    seen_urls = set()
    jobs = []

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/rss+xml, application/xml, text/xml, */*",
    }

    for query in target_queries:
        url = f"{INDEED_BASE_RSS}?q={quote_plus(query)}&l=India&sort=date"
        logger.debug("Fetching Indeed RSS for '%s': %s", query, url)

        try:
            resp = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
            if resp.status_code != 200:
                logger.warning("Indeed RSS returned HTTP %d for query '%s'", resp.status_code, query)
                continue

            feed = feedparser.parse(resp.content)
            for entry in feed.entries:
                link = entry.get("link", "").strip()
                if not link or link in seen_urls:
                    continue
                seen_urls.add(link)

                raw_title = entry.get("title", "")
                title, company_from_title = _parse_indeed_title(raw_title)

                # Summary may contain company / snippet
                summary = _clean_text(entry.get("summary", ""))

                # Date parsing
                pub_date = entry.get("published") or entry.get("updated")
                posted_iso = ""
                if pub_date:
                    try:
                        dt = dateparser.parse(pub_date)
                        if dt and dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        posted_iso = dt.isoformat()
                    except Exception:
                        posted_iso = ""

                # Extract location if mentioned in source / author
                location = "India"

                jobs.append({
                    "title": title,
                    "company": company_from_title,
                    "location": location,
                    "url": link,
                    "posted_date": posted_iso,
                    "source": "Indeed",
                    "comp_if_available": None,
                    "description": summary,
                })

        except Exception as e:
            logger.error("Indeed fetch failed for query '%s': %s", query, e)

    logger.info("Indeed: Fetched %d listings across %d queries", len(jobs), len(target_queries))
    return jobs
