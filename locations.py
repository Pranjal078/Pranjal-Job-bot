"""
locations.py — City detection and location priority weights.

Bengaluru is pinned first. The other cities are weighted by how likely a matching
job is to be there ("availability probability"): seeded from live counts on
19 Dec 2026 (Indeed + foundit, target roles), then recomputed weekly from the
bot's own history of jobs that passed the guardrails (rolling 28 days).
"""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

CITY_ALIASES: dict[str, list[str]] = {
    "Bengaluru": ["bengaluru", "bangalore"],
    "Delhi NCR": ["gurugram", "gurgaon", "delhi", "ncr", "noida", "ghaziabad", "faridabad"],
    "Hyderabad": ["hyderabad", "secunderabad"],
    "Pune": ["pune", "pimpri", "hinjewadi"],
    "Mumbai": ["mumbai", "navi mumbai", "thane"],
    "Chennai": ["chennai"],
    "Remote": ["remote", "work from home", "wfh", "anywhere in india"],
}

SEED_WEIGHTS = {
    "Bengaluru": 1.00, "Delhi NCR": 0.39, "Hyderabad": 0.31, "Pune": 0.29,
    "Mumbai": 0.18, "Chennai": 0.16, "Remote": 0.10,
}


def cities_in(location: str) -> list[str]:
    """Canonical cities named in a location string, in CITY_ALIASES order."""
    loc = (location or "").lower()
    found = []
    for city, aliases in CITY_ALIASES.items():
        if any(re.search(r"\b" + re.escape(a) + r"\b", loc) for a in aliases):
            found.append(city)
    return found


def configured_weights(config: dict) -> dict[str, float]:
    cfg = (config or {}).get("location_priority") or {}
    weights = dict(SEED_WEIGHTS)
    weights.update({k: float(v) for k, v in (cfg.get("seed_weights") or {}).items()})
    return weights


def location_weight(location: str, weights: dict[str, float], pinned: str = "Bengaluru") -> tuple[float, str | None]:
    """Best weight among the cities a job names (multi-city jobs take the best one)."""
    cities = cities_in(location)
    if not cities:
        return 0.0, None
    best = max(cities, key=lambda c: (c == pinned, weights.get(c, 0.0)))
    return weights.get(best, 0.0), best


def recompute_weights(db_path: str, config: dict, days: int = 28, min_jobs: int = 30) -> dict[str, float]:
    """
    Weekly re-weighting from the bot's own history: each city's share of jobs that
    passed the guardrails in the last `days`, scaled so the top non-pinned city keeps
    its relative position and the pinned city stays at 1.0.
    Falls back to configured weights when there is too little history.
    """
    weights = configured_weights(config)
    pinned = ((config or {}).get("location_priority") or {}).get("pinned", "Bengaluru")
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        con = sqlite3.connect(db_path)
        rows = con.execute("SELECT location FROM seen_jobs WHERE seen_at >= ?", (since,)).fetchall()
        con.close()
    except sqlite3.Error as e:
        logger.warning("Location weights: could not read history (%s); using seed weights", e)
        return weights
    counts: dict[str, int] = {}
    for (loc,) in rows:
        for city in set(cities_in(loc or "")):
            counts[city] = counts.get(city, 0) + 1
    total = sum(counts.values())
    if total < min_jobs:
        logger.info("Location weights: only %d jobs in history; keeping seed weights", total)
        return weights
    top = max(counts.values())
    learned = {c: round(n / top, 2) for c, n in counts.items()}
    learned[pinned] = 1.0
    for city in weights:
        weights[city] = learned.get(city, 0.05)
    logger.info("Location weights recomputed from %d jobs: %s", total, weights)
    return weights
