"""
score.py — Gemini AI relevance scoring for filtered job listings.

Runs after apply_filters() and before notify() in the pipeline.
Only scores listings that already passed keyword/comp/experience/freshness filters.

Gracefully falls back to existing rule-based scores on any failure:
  - Missing API key
  - API errors / timeouts / rate limits
  - Malformed JSON responses
  - Quota exhaustion (max_llm_calls cap)
"""

import json
import logging
import os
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
Candidate Profile:
- 3 years of experience as Technology Strategy & Transformation Analyst at Deloitte India
- Client domains: Banking, Automotive, Electronics, FMCG
- Technical skills: Cloud FinOps (AWS & GCP cost optimization), Cybersecurity assessments,
  SQL, Python, Power BI, Tableau, data analytics, business intelligence
- Consulting experience: Technology consulting, digital transformation, IT strategy,
  cloud migration, process automation, stakeholder management
- Target roles: Business Analyst, Product Analyst, Analytics Consultant, Data Analyst,
  FinOps Analyst, Technical Consultant, Technology Consultant, Solutions Consultant,
  Implementation Consultant, Data Consultant, BI Consultant, Cloud Consultant
- Seniority: Mid-level (~3 YOE). NOT looking for: entry-level/intern/fresher roles,
  or senior roles (5+ YOE, Lead, Principal, Manager, Director, VP, Partner)
- NOT looking for: Management Consulting, Strategy Consulting, Business Consulting,
  HR/Legal/Tax/Audit Consulting
- Location: India (any major city) or Remote
- Compensation floor: ₹10 LPA or equivalent
- Target companies include: JPMorgan Chase, Wells Fargo, Mastercard, American Express,
  Citi, HSBC, Barclays, Deutsche Bank, Goldman Sachs, Visa, PayPal, Standard Chartered,
  Walmart, Target, Flipkart, Swiggy, PhonePe, Razorpay, Freshworks, Fractal Analytics,
  Tiger Analytics, Genpact, WNS, EXL, PwC, Deloitte, Accenture, Capgemini, and similar
  top-tier firms in banking, fintech, consulting, analytics, and tech.
""".strip()


# ─────────────────────────────────────────────────────────────────────────────
# Gemini API interaction
# ─────────────────────────────────────────────────────────────────────────────

RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "relevance_score": {
            "type": "integer",
            "description": "0-100 relevance score for how well this job matches the candidate profile",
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
    },
    "required": ["relevance_score", "one_line_reason", "flags"],
}


def _build_prompt(job: dict) -> str:
    """Build the scoring prompt for a single job listing."""
    title = job.get("title", "Unknown")
    company = job.get("company", "Unknown")
    location = job.get("location", "Unknown")
    source = job.get("source", "")
    description = job.get("description", "")
    comp = job.get("comp_if_available", "Not specified")

    # Truncate description to ~1500 chars to control token usage
    if len(description) > 1500:
        description = description[:1500] + "..."

    return f"""{PROFILE_SUMMARY}

---

Job Listing to Score:
- Title: {title}
- Company: {company}
- Location: {location}
- Source: {source}
- Compensation: {comp}
- Description: {description}

---

Score this job listing for the candidate above. Return a JSON object with:
1. relevance_score (0-100): How well does this job match the candidate's profile, skills, experience level, and career goals?
2. one_line_reason: One concise sentence explaining the score.
3. flags: List any concerns (empty list if none). Examples: "entry-level despite title", "requires 5+ years", "management consulting not technical", "domain mismatch".

Scoring guidelines:
- 80-100: Excellent match — right title, right seniority, target company or domain, India/remote location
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

        # Clamp score to 0-100
        result["relevance_score"] = max(0, min(100, int(result["relevance_score"])))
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
    model_name = ai_config.get("model", "gemini-3.6-flash")
    max_calls = ai_config.get("max_llm_calls_per_run", 30)
    timeout = ai_config.get("timeout_seconds", 10)
    blend_config = ai_config.get("score_blend", {})
    rule_weight = blend_config.get("rule_weight", 0.4)
    ai_weight = blend_config.get("ai_weight", 0.6)

    logger.info(
        "AI scoring: model=%s, max_calls=%d, blend=%.0f%% rule + %.0f%% AI",
        model_name, max_calls, rule_weight * 100, ai_weight * 100,
    )

    genai.configure(api_key=api_key)
    model = genai.GenerativeModel(model_name)

    # Score jobs (up to max_calls)
    scored_count = 0
    total_prompt_tokens = 0
    total_completion_tokens = 0

    for job in jobs:
        if scored_count >= max_calls:
            logger.info("Reached max LLM calls cap (%d) — remaining %d jobs keep rule-based scores",
                        max_calls, len(jobs) - scored_count)
            break

        prompt = _build_prompt(job)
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
            time.sleep(0.3)

    # Re-sort all jobs by final relevance score (descending)
    jobs.sort(key=lambda j: j.get("relevance_score", 0.0), reverse=True)

    logger.info(
        "AI scoring complete: %d/%d jobs scored | tokens used — prompt: %d, completion: %d, total: %d",
        scored_count, len(jobs),
        total_prompt_tokens, total_completion_tokens,
        total_prompt_tokens + total_completion_tokens,
    )

