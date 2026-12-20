"""
experience.py — Experience-band guardrail.

Rule (config `experience:` block):
  * core     the job's band sits inside the core range (default 1-4 years):
             1-3, 2-4, 3-4, "2 years", "4 yrs". Open-ended "N+" passes when N is
             between the core floor and `stretch.max_floor` (default 3).
  * stretch  the band starts inside the core range but runs past it (2-5, 3-6).
             Shown in a separate, capped digest section when stretch is enabled.
  * drop     the band starts below the core floor (0-2, 0-3) or above
             `stretch.max_floor` (4-7, 5+, 6-10).
  * unknown  no experience stated. Kept, with a score penalty.

Structured fields from job boards ("2-5 Yrs" on iimjobs/Naukri, "Experience: 5-8 Years"
on foundit) are preferred over numbers found in free text.
"""

from __future__ import annotations

import re

_YRS = r"(?:years?|yrs?)"
_RANGE_RE = re.compile(r"\b(\d{1,2})\s*(?:-|–|to)\s*(\d{1,2})\s*\+?\s*" + _YRS, re.IGNORECASE)
_PLUS_RE = re.compile(r"\b(\d{1,2})\s*\+\s*" + _YRS, re.IGNORECASE)
_MIN_RE = re.compile(r"\b(?:minimum|min\.?|at least|atleast)\s+(?:of\s+)?(\d{1,2})\s*\+?\s*" + _YRS, re.IGNORECASE)
_SINGLE_RE = re.compile(r"\b(\d{1,2})\s*" + _YRS + r"\s+(?:of\s+)?(?:relevant\s+|work\s+|professional\s+|total\s+)?(?:experience|exp)\b",
                        re.IGNORECASE)

DEFAULTS = {
    "core_min": 1,
    "core_max": 4,
    "stretch_enabled": True,
    "stretch_max_floor": 3,
    "stretch_daily_cap": 5,
    "unknown_penalty": 10,
}


def settings(config: dict) -> dict:
    """Merged experience settings from config['experience'] (with defaults)."""
    raw = (config or {}).get("experience") or {}
    out = dict(DEFAULTS)
    core = raw.get("core_range")
    if isinstance(core, (list, tuple)) and len(core) == 2:
        out["core_min"], out["core_max"] = int(core[0]), int(core[1])
    stretch = raw.get("stretch") or {}
    if "enabled" in stretch:
        out["stretch_enabled"] = bool(stretch["enabled"])
    if "max_floor" in stretch:
        out["stretch_max_floor"] = int(stretch["max_floor"])
    if "daily_cap" in stretch:
        out["stretch_daily_cap"] = int(stretch["daily_cap"])
    if "unknown_penalty" in raw:
        out["unknown_penalty"] = int(raw["unknown_penalty"])
    return out


def parse_band(text: str) -> tuple[int, int | None] | None:
    """
    Return (min, max) years from text; max is None for open-ended ("3+ years").
    The first requirement found wins, which on job boards is the headline band.
    """
    if not text:
        return None
    hits = []
    for m in _RANGE_RE.finditer(text):
        lo, hi = int(m.group(1)), int(m.group(2))
        if lo <= hi <= 40:
            hits.append((m.start(), (lo, hi)))
    for m in _PLUS_RE.finditer(text):
        hits.append((m.start(), (int(m.group(1)), None)))
    for m in _MIN_RE.finditer(text):
        hits.append((m.start(), (int(m.group(1)), None)))
    for m in _SINGLE_RE.finditer(text):
        n = int(m.group(1))
        hits.append((m.start(), (n, n)))
    if not hits:
        return None
    hits.sort(key=lambda h: h[0])
    return hits[0][1]


def job_band(job: dict) -> tuple[int, int | None] | None:
    """Band from the job's structured `experience` field, else title, else description."""
    for field in ("experience", "title", "description"):
        band = parse_band(job.get(field) or "")
        if band:
            return band
    return None


def classify(band: tuple[int, int | None] | None, cfg: dict) -> str:
    """'core', 'stretch', 'drop' or 'unknown' for a band under settings `cfg`."""
    if band is None:
        return "unknown"
    lo, hi = band
    core_min, core_max = cfg["core_min"], cfg["core_max"]
    max_floor = cfg["stretch_max_floor"]
    if lo < core_min:
        return "drop"
    if hi is None:  # open-ended "N+"
        return "core" if lo <= max_floor else "drop"
    if hi <= core_max:
        return "core"
    if lo <= max_floor:
        return "stretch" if cfg["stretch_enabled"] else "drop"
    return "drop"


def band_label(band: tuple[int, int | None] | None) -> str:
    if band is None:
        return "exp?"
    lo, hi = band
    if hi is None:
        return f"{lo}+ yrs"
    return f"{lo} yrs" if lo == hi else f"{lo}-{hi} yrs"
