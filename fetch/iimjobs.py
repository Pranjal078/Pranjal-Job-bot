"""
fetch/iimjobs.py — Fetch analytics, consulting, and finance listings from IIMJobs public RSS feeds.

URL format:
    https://www.iimjobs.com/rss/analytics.xml
    https://www.iimjobs.com/rss/consulting.xml
    https://www.iimjobs.com/rss/banking-finance.xml

No login or API credentials required.
"""

import html
import logging
import re
from datetime import datetime, timezone

import feedparser
import requests
from dateutil import parser as dateparser

logger = logging.getLogger(__name__)

IIMJOBS_FEEDS = [
    ("Analytics & BI", "https://www.iimjobs.com/rss/analytics.xml"),
    ("Consulting", "https://www.iimjobs.com/rss/consulting.xml"),
    ("Banking & Finance", "https://www.iimjobs.com/rss/banking-finance.xml"),
]
REQUEST_TIMEOUT = 12
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def _clean_text(raw_html: str) -> str:
    """Strip HTML tags and unescape entities."""
    clean = re.sub(r"<[^>]+>", " ", raw_html or "")
    return html.unescape(clean).strip()


def _parse_title(raw_title: str) -> tuple[str, str]:
    """
    Parse title and company from IIMJobs RSS item title.
    Common pattern: 'Role Title - Company Name' or 'Role Title (X-Y yrs) - Company'
    """
    parts = raw_title.split(" - ")
    if len(parts) >= 2:
        title = parts[0].strip()
        company = parts[-1].strip()
        return title, company
    return raw_title.strip(), "IIMJobs Recruiter"


def fetch(config: dict) -> list[dict]:
    """
    Fetch job listings from IIMJobs public category RSS feeds.

    Args:
        config: Parsed config.yaml dict.

    Returns:
        List of normalized job dicts.
    """
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/rss+xml, application/xml, text/xml, */*",
    }

    seen_urls = set()
    jobs = []

    for category, feed_url in IIMJOBS_FEEDS:
        logger.debug("Fetching IIMJobs RSS for '%s': %s", category, feed_url)
        try:
            resp = requests.get(feed_url, headers=headers, timeout=REQUEST_TIMEOUT)
            if resp.status_code != 200:
                logger.warning("IIMJobs RSS returned HTTP %d for %s", resp.status_code, category)
                continue

            feed = feedparser.parse(resp.content)
            for entry in feed.entries:
                link = entry.get("link", "").strip()
                if not link or link in seen_urls:
                    continue
                seen_urls.add(link)

                raw_title = entry.get("title", "")
                title, company = _parse_title(raw_title)
                summary = _clean_text(entry.get("summary", "") or entry.get("description", ""))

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

                # Look for compensation cues in summary if mentioned (e.g. "12-18 LPA")
                comp_match = re.search(r"(\d+(?:\.\d+)?\s*(?:-|to)\s*\d+(?:\.\d+)?\s*(?:lpa|lac|lakh))", summary, re.IGNORECASE)
                comp_str = comp_match.group(1).upper() if comp_match else None

                # Look for location cues
                location_match = re.search(r"\b(?:Gurgaon|Gurugram|Noida|Delhi|NCR|Bangalore|Bengaluru|Mumbai|Pune|Hyderabad|Chennai|Kolkata|Remote)\b", summary, re.IGNORECASE)
                location = location_match.group(0).capitalize() if location_match else "India"

                jobs.append({
                    "title": title,
                    "company": company,
                    "location": location,
                    "url": link,
                    "posted_date": posted_iso,
                    "source": "IIMJobs",
                    "comp_if_available": comp_str,
                    "description": summary,
                })

        except Exception as e:
            logger.error("IIMJobs fetch failed for %s: %s", category, e)

    logger.info("IIMJobs: Fetched %d listings across %d categories", len(jobs), len(IIMJOBS_FEEDS))
    return jobs
