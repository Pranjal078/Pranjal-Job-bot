"""
rank.py — Final ranking and digest buckets (runs after AI scoring).

final = 0.40 fit (AI score, else rule score)
      + 0.20 requirement coverage (AI evidence match, else fit)
      + 0.15 location weight (Bengaluru pinned at 1.0)
      + 0.10 target company or recruiter invite
      + 0.10 apply path (company site / recruiter > job board > remote feed)
      + 0.05 freshness
      - penalty when experience is not stated

Buckets: apply_today (>= thresholds.apply_today), worth_a_look (>= thresholds.worth_a_look),
stretch (band runs past the core range, capped per run), hidden (below thresholds).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from experience import settings as exp_settings
from filter import parse_job_date

logger = logging.getLogger(__name__)

DEFAULT_WEIGHTS = {"fit": 0.40, "coverage": 0.20, "location": 0.15, "target": 0.10,
                   "apply_path": 0.10, "freshness": 0.05}
DEFAULT_THRESHOLDS = {"apply_today": 75, "worth_a_look": 60}
EXTRA_TARGETS = ["hsbc", "american express", "amex", "jpmorgan", "j.p. morgan", "jp morgan",
                 "mastercard", "walmart", "wells fargo"]


def _targets(config: dict) -> list[str]:
    names = [t.get("name", "").lower() for t in config.get("company_targets", []) if t.get("name")]
    names += [n.lower() for n in (config.get("ranking") or {}).get("extra_target_companies", [])]
    return list(dict.fromkeys(names + EXTRA_TARGETS))


def _is_target(company: str, targets: list[str]) -> bool:
    c = (company or "").lower()
    return any(t and t in c for t in targets)


def _apply_path(job: dict) -> float:
    src = job.get("source", "")
    if job.get("recruiter_invite") or job.get("is_company_career") or src.endswith("Careers"):
        return 100.0
    if src in ("RemoteOK", "WeWorkRemotely"):
        return 40.0
    return 60.0


def _freshness(job: dict, now: datetime) -> float:
    dt = parse_job_date(job.get("posted_date", ""))
    if dt is None:
        return 40.0
    age_days = (now - dt).total_seconds() / 86400
    return 100.0 if age_days <= 1 else 60.0 if age_days <= 3 else 20.0


def final_score(job: dict, config: dict, targets: list[str], now: datetime | None = None) -> float:
    now = now or datetime.now(timezone.utc)
    w = dict(DEFAULT_WEIGHTS)
    w.update((config.get("ranking") or {}).get("weights") or {})
    fit = float(job.get("ai_score", job.get("relevance_score", 50.0)))
    coverage = float(job.get("coverage", fit))
    target = 100.0 if (_is_target(job.get("company", ""), targets) or job.get("recruiter_invite")) else 0.0
    score = (w["fit"] * fit + w["coverage"] * coverage + w["location"] * 100 * float(job.get("location_weight", 0.0))
             + w["target"] * target + w["apply_path"] * _apply_path(job) + w["freshness"] * _freshness(job, now))
    if job.get("exp_bucket") == "unknown":
        score -= exp_settings(config)["unknown_penalty"]
    return round(max(0.0, min(100.0, score)), 1)


def rank_jobs(jobs: list[dict], config: dict) -> list[dict]:
    """Score, bucket and order jobs. Returns the jobs to send (hidden ones are left out)."""
    thresholds = dict(DEFAULT_THRESHOLDS)
    thresholds.update((config.get("ranking") or {}).get("thresholds") or {})
    if jobs and not any("ai_score" in j for j in jobs):
        # AI scoring was skipped (no key / quota / outage): rule scores run lower, so relax
        # the thresholds instead of sending an empty digest.
        relax = (config.get("ranking") or {}).get("no_ai_relax", 10)
        thresholds = {k: v - relax for k, v in thresholds.items()}
        logger.warning("Ranking without AI scores — thresholds relaxed by %d to %s", relax, thresholds)
    exp_cfg = exp_settings(config)
    targets = _targets(config)
    now = datetime.now(timezone.utc)
    for job in jobs:
        job["final_score"] = final_score(job, config, targets, now)
        job["target_company"] = _is_target(job.get("company", ""), targets)
        if job.get("exp_bucket") == "stretch":
            job["bucket"] = "stretch" if job["final_score"] >= thresholds["worth_a_look"] else "hidden"
        elif job["final_score"] >= thresholds["apply_today"]:
            job["bucket"] = "apply_today"
        elif job["final_score"] >= thresholds["worth_a_look"]:
            job["bucket"] = "worth_a_look"
        else:
            job["bucket"] = "hidden"
    jobs.sort(key=lambda j: j["final_score"], reverse=True)
    stretch = [j for j in jobs if j["bucket"] == "stretch"]
    for j in stretch[exp_cfg["stretch_daily_cap"]:]:
        j["bucket"] = "hidden"
    send = [j for j in jobs if j["bucket"] != "hidden"]
    counts = {b: sum(1 for j in jobs if j["bucket"] == b) for b in ("apply_today", "worth_a_look", "stretch", "hidden")}
    logger.info("Ranking: %s", counts)
    return send
