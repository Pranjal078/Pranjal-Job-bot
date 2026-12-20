"""
score.py — Two-lane resume scoring (Gemini AI + rule-based) for filtered job listings.

Runs after apply_filters() and before notify() in the pipeline.
Only scores listings that already passed keyword/comp/experience/freshness filters.

Each job is scored against two resume profiles ("lanes", defined under
`resume_lanes` in config.yaml):
  Lane A — AI consulting and FinOps
  Lane B — Data / Business Analyst
and tagged with the lane that fits better:
  job["lane"]          "A" / "B" (None if no signal and no AI score)
  job["lane_name"]     human-readable lane name
  job["lane_keyword_hits"]  {"A": int, "B": int}  (rule-based, always set)
  job["ai_lane_scores"]     {"A": 0-100, "B": 0-100} (only when Gemini scored it)
A keyword-based lane tag is always applied; Gemini (when available)
scores both lanes in a single call and overrides it.

Gracefully falls back to existing rule-based scores on any failure:
  - Missing API key
  - API errors / timeouts / rate limits
  - Malformed JSON responses
  - Quota exhaustion (max_llm_calls cap)
"""

import json
import logging
import os
import re
import time
from typing import Any

logger = logging.getLogger("score")

# Import Gemini SDK at module level so it loads once (avoids iCloud FS timeouts
# when importing deep dependency trees mid-pipeline).
try:
    import google.generativeai as genai
    _GENAI_AVAILABLE = True
except (ImportError, OSError, TimeoutError) as _import_err:
    genai = None  # type: ignore[assignment]
    _GENAI_AVAILABLE = False
    logger.debug("google-generativeai not available: %s", _import_err)

# ─────────────────────────────────────────────────────────────────────────────
# Profile summary (baked-in context for the LLM prompt)
# ─────────────────────────────────────────────────────────────────────────────

PROFILE_SUMMARY = """
Candidate profile (evidence-tagged; never treat a skill as stronger than its tag):
- ~3 years as Technology Strategy & Transformation Analyst at Deloitte India (ex-Deloitte, immediate joiner)
- [WORK] Cloud FinOps on AWS and GCP: spend analysis, cost drivers, savings opportunities,
  FinOps roadmap ownership, cost visibility / accountability / governance
- [WORK] Enterprise SDLC governance platform: business requirements turned into user stories and workflows
- [WORK] Technology governance, cybersecurity assessments, stakeholder management;
  clients in banking, automotive, electronics and FMCG
- [PROJECT] SQL (pizza sales analysis), Python (stock market analysis and visualisation),
  FinOps cost-optimisation portfolio MVP with an AI-generated reporting layer
- [LEARNING] Data science syllabus, LLM / RAG / agent basics, Power BI
- No hands-on SQL or Python in a paid role: jobs that demand years of professional SQL/Python are a gap
- Target lanes: AI Consultant, GenAI Consultant, AI Solutions Analyst, AI Business Analyst, FinOps Analyst
  (Lane A); Data Analyst, Business Analyst, Analytics Consultant, Product Analyst (Lane B)
- Experience band: roles asking 1-4 years fit best; 2-5 / 3-6 are a stretch; 5+ minimum is a mismatch
- NOT looking for: management / strategy / HR / legal / tax / audit consulting, sales, recruiting
- Location priority: Bengaluru first, then Delhi NCR, Hyderabad, Pune, Mumbai, Chennai, remote (India)
- Priority companies: HSBC, Wells Fargo, American Express, JPMorgan Chase, Mastercard, Walmart Global Tech,
  other GCCs, analytics consulting firms and funded product companies
""".strip()

PROFILE_ENV = "PROFILE_EVIDENCE"   # optional GitHub secret: replaces PROFILE_SUMMARY


def profile_text() -> str:
    """Evidence-tagged profile: the PROFILE_EVIDENCE secret if set, else PROFILE_SUMMARY."""
    return (os.environ.get(PROFILE_ENV, "").strip() or PROFILE_SUMMARY)[:6000]


# ─────────────────────────────────────────────────────────────────────────────
# Resume lanes
# ─────────────────────────────────────────────────────────────────────────────

DEFAULT_LANES: dict[str, dict] = {
    "A": {
        "name": "AI consulting and FinOps",
        "summary": (
            "Target roles: AI Consultant, GenAI Consultant, AI Solutions Analyst, AI Business Analyst, "
            "FinOps Analyst, cloud cost analyst and Cloud Consultant, including AI applied to cloud "
            "cost and finance."
        ),
        "keywords": [
            "ai", "genai", "gen ai", "generative ai", "llm", "machine learning", "ml",
            "artificial intelligence", "agentic", "copilot", "prompt", "nlp", "ai solutions",
            "ai consultant", "data science", "automation",
            "finops", "cloud cost", "cost optimization", "cost optimisation", "cloud financial",
            "billing", "chargeback", "showback", "savings plan", "reserved instance", "aws", "gcp",
            "azure", "cloud economics", "cost analyst", "cloud consultant", "cloud spend",
            "unit economics", "consulting", "consultant", "strategy", "transformation",
        ],
    },
    "B": {
        "name": "Data / Business Analyst",
        "summary": (
            "Target roles: Data Analyst, Business Analyst, BI / Business Intelligence Analyst, "
            "Product Analyst and analytics roles."
        ),
        "keywords": [
            "data analyst", "business analyst", "analytics", "bi analyst", "sql", "power bi", "tableau",
            "excel", "dashboard", "dashboards", "reporting", "bi", "business intelligence",
            "product analyst", "insights", "kpi", "kpis", "mis", "data visualization",
            "data visualisation", "brd", "frd", "uat", "requirements", "stakeholder",
        ],
    },
}


RESUME_ENV = {"A": "RESUME_LANE_A", "B": "RESUME_LANE_B"}
RESUME_VARIANTS = ["HSBC", "Wells Fargo", "Mastercard", "Amex", "BDO", "General BA", "Lane A (AI / FinOps)"]
MAX_RESUME_CHARS = 4000


def get_lanes(config: dict) -> dict[str, dict]:
    """
    Return the resume lanes from config (falling back to the defaults per field).

    The full resume text for each lane can be supplied through the RESUME_LANE_A /
    RESUME_LANE_B environment variables (GitHub secrets), which keeps it out of
    the public repo. When set, it replaces that lane's `summary`.
    """
    configured = config.get("resume_lanes") or {}
    lanes = {}
    for key in ("A", "B"):
        merged = dict(DEFAULT_LANES[key])
        merged.update({k: v for k, v in (configured.get(key) or {}).items() if v})
        resume = os.environ.get(RESUME_ENV[key], "").strip()
        if resume:
            merged["summary"] = resume[:MAX_RESUME_CHARS]
        lanes[key] = merged
    return lanes


def _keyword_hits(text: str, keywords: list[str]) -> int:
    return sum(1 for kw in keywords if re.search(r"\b" + re.escape(kw.lower()) + r"\b", text))


def rule_lane_scores(job: dict, lanes: dict[str, dict]) -> dict[str, int]:
    """Keyword score per lane: title hits count 3x, description hits 1x."""
    title = (job.get("title") or "").lower()
    desc = (job.get("description") or "").lower()
    return {
        key: 3 * _keyword_hits(title, lane.get("keywords", [])) + _keyword_hits(desc, lane.get("keywords", []))
        for key, lane in lanes.items()
    }


def _set_lane(job: dict, scores: dict[str, int], lanes: dict[str, dict], field: str) -> None:
    job[field] = dict(scores)
    a, b = scores.get("A", 0), scores.get("B", 0)
    if a == b == 0:
        lane = None
    elif a == b:
        # Tie: keep an earlier (AI) decision if any, else prefer B (the closer match to past experience)
        lane = job.get("lane") or "B"
    else:
        lane = "A" if a > b else "B"
    job["lane"] = lane
    job["lane_name"] = lanes[lane]["name"] if lane else None


def assign_rule_lanes(jobs: list[dict], config: dict) -> None:
    """Tag every job with its better-fitting lane using keyword matches only."""
    lanes = get_lanes(config)
    for job in jobs:
        _set_lane(job, rule_lane_scores(job, lanes), lanes, "lane_keyword_hits")


# ─────────────────────────────────────────────────────────────────────────────
# Gemini API interaction
# ─────────────────────────────────────────────────────────────────────────────

RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "lane_a_score": {
            "type": "integer",
            "description": "0-100 fit of this job for the Lane A resume",
        },
        "lane_b_score": {
            "type": "integer",
            "description": "0-100 fit of this job for the Lane B resume",
        },
        "relevance_score": {
            "type": "integer",
            "description": "0-100 overall relevance: the higher of the two lane scores",
        },
        "one_line_reason": {
            "type": "string",
            "description": "One concise sentence explaining why this score was given",
        },
        "flags": {
            "type": "array",
            "items": {"type": "string"},
            "description": "List of concerns like 'entry-level despite title', 'requires domain I lack', 'senior role mismatch'",
        },
        "must_haves_met": {
            "type": "array", "items": {"type": "string"},
            "description": "JD must-have requirements the candidate meets, each suffixed with (work), (project) or (learning)",
        },
        "must_haves_missing": {
            "type": "array", "items": {"type": "string"},
            "description": "JD must-have requirements the candidate does not meet",
        },
        "coverage": {
            "type": "integer",
            "description": "0-100 share of JD must-haves met, weighting work evidence 1.0, project 0.6, learning 0.3",
        },
        "honest_gap": {
            "type": "string",
            "description": "The single biggest gap to prepare for, in one short sentence ('' if none)",
        },
        "resume_variant": {
            "type": "string",
            "description": "Which resume to send: one of the listed variants",
        },
    },
    "required": ["lane_a_score", "lane_b_score", "relevance_score", "one_line_reason", "flags",
                 "must_haves_met", "must_haves_missing", "coverage", "honest_gap", "resume_variant"],
}


def _build_prompt(job: dict, lanes: dict[str, dict] | None = None) -> str:
    """Build the two-lane scoring prompt for a single job listing."""
    lanes = lanes or DEFAULT_LANES
    title = job.get("title", "Unknown")
    company = job.get("company", "Unknown")
    location = job.get("location", "Unknown")
    source = job.get("source", "")
    description = job.get("description", "")
    comp = job.get("comp_if_available", "Not specified")

    # Truncate description to control token usage
    if len(description) > 4000:
        description = description[:4000] + "..."
    experience = job.get("experience") or job.get("exp_band") or "not stated"
    variants = ", ".join(RESUME_VARIANTS)

    return f"""{profile_text()}

The candidate applies with one of two resumes:
### Lane A ({lanes["A"]["name"]}) resume:
{lanes["A"]["summary"]}

### Lane B ({lanes["B"]["name"]}) resume:
{lanes["B"]["summary"]}

---

Job Listing to Score:
- Title: {title}
- Company: {company}
- Location: {location}
- Source: {source}
- Compensation: {comp}
- Experience asked: {experience}
- Description: {description}

---

Score this job listing for the candidate above, once per resume lane. Return a JSON object with:
1. lane_a_score (0-100): How well does this job fit the candidate applying with the Lane A resume?
2. lane_b_score (0-100): How well does this job fit the candidate applying with the Lane B resume?
3. relevance_score (0-100): The higher of lane_a_score and lane_b_score.
4. one_line_reason: One concise sentence explaining the score and which lane fits better.
5. flags: List any concerns (empty list if none). Examples: "entry-level despite title", "requires 5+ years", "management consulting not technical", "domain mismatch".

6. must_haves_met / must_haves_missing: split the job's must-have requirements (skills, tools, years,
   domain) and match each against the profile tags. Suffix each met item with (work), (project) or
   (learning). Never count a [PROJECT] or [LEARNING] skill as professional experience.
7. coverage (0-100): weighted share of must-haves met (work 1.0, project 0.6, learning 0.3).
   If the description is too short to list requirements, judge from title and company and stay below 70.
8. honest_gap: the biggest gap to prepare for, in one short sentence.
9. resume_variant: one of {variants}. Use a company-specific variant only for that company.

Scoring guidelines:
- 80-100: Excellent match — right title, right seniority (1-4 years), target company or domain, India metro or remote-India location
- 60-79: Good match — mostly aligned but minor gaps (e.g. slightly different title, unknown company)
- 40-59: Partial match — some relevant elements but significant gaps
- 0-39: Poor match — wrong seniority, wrong domain, wrong location, or mismatched role type
"""


def _call_gemini(model, prompt: str, timeout: int = 10) -> dict | None:
    """
    Call the Gemini API and return parsed JSON response.

    Returns None on any failure (timeout, rate limit, bad JSON, etc.).
    """
    try:
        response = model.generate_content(
            prompt,
            generation_config={
                "response_mime_type": "application/json",
                "response_schema": RESPONSE_SCHEMA,
                "temperature": 0.1,  # Low temp for consistent scoring
            },
            request_options={"timeout": timeout},
        )

        if not response.text:
            logger.warning("Gemini returned empty response")
            return None

        result = json.loads(response.text)

        # Validate required fields
        if "relevance_score" not in result:
            logger.warning("Gemini response missing relevance_score: %s", response.text[:200])
            return None

        # Clamp scores to 0-100
        result["relevance_score"] = max(0, min(100, int(result["relevance_score"])))
        for key in ("lane_a_score", "lane_b_score"):
            if key in result:
                try:
                    result[key] = max(0, min(100, int(result[key])))
                except (TypeError, ValueError):
                    result.pop(key)
        if "lane_a_score" in result and "lane_b_score" in result:
            result["relevance_score"] = max(result["lane_a_score"], result["lane_b_score"])
        result.setdefault("one_line_reason", "")
        result.setdefault("flags", [])

        # Log token usage if available
        if hasattr(response, "usage_metadata") and response.usage_metadata:
            meta = response.usage_metadata
            prompt_tokens = getattr(meta, "prompt_token_count", 0)
            completion_tokens = getattr(meta, "candidates_token_count", 0)
            logger.debug(
                "Gemini tokens — prompt: %d, completion: %d, total: %d",
                prompt_tokens, completion_tokens, prompt_tokens + completion_tokens,
            )
            return {**result, "_prompt_tokens": prompt_tokens, "_completion_tokens": completion_tokens}

        return result

    except json.JSONDecodeError as e:
        logger.warning("Gemini returned invalid JSON: %s", e)
        return None
    except Exception as e:
        error_str = str(e).lower()
        if "429" in error_str or "rate" in error_str or "quota" in error_str:
            logger.warning("Gemini rate limit / quota hit: %s", e)
        elif "timeout" in error_str or "deadline" in error_str:
            logger.warning("Gemini call timed out: %s", e)
        else:
            logger.warning("Gemini API call failed: %s", e)
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────────────────────────────

def score_jobs(jobs: list[dict], config: dict) -> None:
    """
    Score filtered job listings using the Gemini API.

    Mutates jobs in-place:
      - Adds ai_score, ai_reason, ai_flags to each scored job.
      - Blends ai_score with existing rule-based relevance_score.
      - Re-sorts jobs by final blended score (descending).
      - Updates 'highlighted' flag based on new score.

    Falls back gracefully to existing rule-based scores on any failure.

    Args:
        jobs:   List of job dicts that already passed apply_filters().
        config: Full parsed config.yaml dict.
    """
    ai_config = config.get("ai_scoring", {})

    # Lane tagging by keywords always runs, so jobs carry a lane even without Gemini.
    assign_rule_lanes(jobs, config)

    # Check if AI scoring is enabled
    if not ai_config.get("enabled", True):
        logger.info("AI scoring disabled in config — using rule-based scores only")
        return

    # Check for API key
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        logger.warning("GEMINI_API_KEY not set — skipping AI scoring, using rule-based scores")
        return

    if not jobs:
        logger.info("No jobs to score")
        return

    # Check module-level import
    if not _GENAI_AVAILABLE:
        logger.warning("google-generativeai not available — skipping AI scoring")
        return

    try:
        _score_jobs_impl(jobs, config, ai_config, api_key)
    except (OSError, TimeoutError) as e:
        logger.warning("AI scoring aborted due to OS/filesystem error: %s — keeping rule-based scores", e)
    except Exception as e:
        logger.warning("AI scoring aborted due to unexpected error: %s — keeping rule-based scores", e)


def _score_jobs_impl(jobs: list[dict], config: dict, ai_config: dict, api_key: str) -> None:
    """Inner implementation of score_jobs, separated so the caller can catch OS-level errors."""
    # Configure API
    model_name = ai_config.get("model", "gemini-3.5-flash")
    max_calls = ai_config.get("max_llm_calls_per_run", 30)
    timeout = ai_config.get("timeout_seconds", 25)
    blend_config = ai_config.get("score_blend", {})
    rule_weight = blend_config.get("rule_weight", 0.4)
    ai_weight = blend_config.get("ai_weight", 0.6)

    logger.info(
        "AI scoring: model=%s, max_calls=%d, blend=%.0f%% rule + %.0f%% AI",
        model_name, max_calls, rule_weight * 100, ai_weight * 100,
    )

    genai.configure(api_key=api_key)
    model = genai.GenerativeModel(model_name)
    lanes = get_lanes(config)

    # Score jobs (up to max_calls)
    scored_count = 0
    total_prompt_tokens = 0
    total_completion_tokens = 0

    # Spend the AI budget on the most promising jobs first: rule score plus location priority.
    jobs.sort(key=lambda j: j.get("relevance_score", 0.0) + 30 * j.get("location_weight", 0.0), reverse=True)

    for job in jobs:
        if scored_count >= max_calls:
            logger.info("Reached max LLM calls cap (%d) — remaining %d jobs keep rule-based scores",
                        max_calls, len(jobs) - scored_count)
            break

        prompt = _build_prompt(job, lanes)
        result = _call_gemini(model, prompt, timeout=timeout)

        if result is None:
            logger.debug("AI scoring failed for '%s' @ %s — keeping rule-based score",
                         job.get("title", "?"), job.get("company", "?"))
            continue

        # Store AI results on the job dict
        ai_score = result["relevance_score"]
        job["ai_score"] = ai_score
        job["ai_reason"] = result["one_line_reason"]
        job["ai_flags"] = result["flags"]
        for key in ("must_haves_met", "must_haves_missing", "honest_gap", "resume_variant"):
            if result.get(key):
                job[key] = result[key]
        if isinstance(result.get("coverage"), (int, float)):
            job["coverage"] = max(0, min(100, int(result["coverage"])))
        if "lane_a_score" in result and "lane_b_score" in result:
            _set_lane(job, {"A": result["lane_a_score"], "B": result["lane_b_score"]}, lanes, "ai_lane_scores")

        # Blend scores
        rule_score = job.get("relevance_score", 50.0)
        blended = rule_weight * rule_score + ai_weight * ai_score
        job["relevance_score"] = min(100.0, blended)
        job["highlighted"] = bool(job["relevance_score"] >= 60.0)

        # Track token usage
        total_prompt_tokens += result.get("_prompt_tokens", 0)
        total_completion_tokens += result.get("_completion_tokens", 0)

        scored_count += 1

        # Brief pause between calls to be respectful of rate limits
        if scored_count < max_calls and scored_count < len(jobs):
            time.sleep(1.0)

    # Re-sort all jobs by final relevance score (descending)
    jobs.sort(key=lambda j: j.get("relevance_score", 0.0), reverse=True)

    logger.info(
        "AI scoring complete: %d/%d jobs scored | tokens used — prompt: %d, completion: %d, total: %d",
        scored_count, len(jobs),
        total_prompt_tokens, total_completion_tokens,
        total_prompt_tokens + total_completion_tokens,
    )

