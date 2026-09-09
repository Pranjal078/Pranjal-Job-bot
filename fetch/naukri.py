"""
fetch/naukri.py — Fetch job listings from Naukri.com via public unauthenticated search API.

Queries public search endpoints with browser headers.
Falls back gracefully if bot protection / rate limits are encountered.
No login automation or credential scraping used.
"""

import html
import logging
import re
from datetime import datetime, timezone
from urllib.parse import quote_plus

import requests
from dateutil import parser as dateparser

logger = logging.getLogger(__name__)

NAUKRI_SEARCH_API = "https://www.naukri.com/jobapi/v3/search"
REQUEST_TIMEOUT = 10
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
DEFAULT_QUERIES = [
    "Business Analyst",
    "Product Analyst",
    "Analytics Consultant",
]


def _clean_text(raw_html: str) -> str:
    """Strip HTML tags and unescape entities."""
    clean = re.sub(r"<[^>]+>", " ", raw_html or "")
    return html.unescape(clean).strip()


def fetch(config: dict) -> list[dict]:
    """
    Fetch jobs from Naukri public search API.

    Args:
        config: Parsed config.yaml dict.

    Returns:
        List of normalized job dicts.
    """
    queries = config.get("filters", {}).get("title_keywords", DEFAULT_QUERIES)
    target_queries = [q for q in queries if q.lower() not in ("analyst", "consultant")][:3]
    if not target_queries:
        target_queries = DEFAULT_QUERIES

    target_exp = config.get("filters", {}).get("target_experience_years", 3)

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "appid": "109",
        "systemid": "Naukri",
        "clientid": "d3skt0p",
    }

    seen_urls = set()
    jobs = []

    for query in target_queries:
        params = {
            "noOfResults": 20,
            "urlType": "search_by_keyword",
            "searchType": "adv",
            "keyword": query,
            "k": query,
            "experience": target_exp,
            "sortType": "date",
        }

        try:
            resp = requests.get(NAUKRI_SEARCH_API, headers=headers, params=params, timeout=REQUEST_TIMEOUT)
            if resp.status_code == 403:
                logger.info("Naukri: Search API protected by Cloudflare/WAF (HTTP 403). Skipping query '%s'", query)
                continue
            if resp.status_code != 200:
                logger.debug("Naukri: HTTP %d for query '%s'", resp.status_code, query)
                continue

            data = resp.json()
            job_details = data.get("jobDetails", [])

            for item in job_details:
                jd_url = item.get("jdURL", "")
                if not jd_url:
                    continue
                if not jd_url.startswith("http"):
                    jd_url = f"https://www.naukri.com{jd_url}"

                if jd_url in seen_urls:
                    continue
                seen_urls.add(jd_url)

                title = item.get("title", "")
                company = item.get("companyName", "Naukri Employer")
                desc = _clean_text(item.get("jobDescription", ""))

                # Extract location and salary from placeholders
                location = "India"
                comp_str = None
                placeholders = item.get("placeholders", [])
                for p in placeholders:
                    p_type = p.get("type", "")
                    p_label = p.get("label", "")
                    if p_type == "location" and p_label:
                        location = p_label
                    elif p_type == "salary" and p_label and "not disclosed" not in p_label.lower():
                        comp_str = p_label

                # Date
                created_epoch = item.get("createdDate")
                posted_iso = ""
                if created_epoch:
                    try:
                        dt = datetime.fromtimestamp(created_epoch / 1000, tz=timezone.utc)
                        posted_iso = dt.isoformat()
                    except Exception:
                        posted_iso = ""

                jobs.append({
                    "title": title,
                    "company": company,
                    "location": location,
                    "url": jd_url,
                    "posted_date": posted_iso,
                    "source": "Naukri",
                    "comp_if_available": comp_str,
                    "description": desc,
                })

        except Exception as e:
            logger.debug("Naukri fetch exception for '%s': %s", query, e)

    logger.info("Naukri: Fetched %d listings across %d queries", len(jobs), len(target_queries))
    return jobs
