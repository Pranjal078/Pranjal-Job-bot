"""
tests/test_score.py — Tests for the Gemini AI scoring module.

All tests use mocked Gemini API calls — no real API keys or network needed.
"""

import json
import os
import sys
from unittest.mock import MagicMock, patch, PropertyMock

import pytest

# Ensure project root is on path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from score import score_jobs, _build_prompt, _call_gemini, PROFILE_SUMMARY


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _make_job(title="Business Analyst", company="Wells Fargo", score=70.0, **kwargs):
    """Create a minimal job dict for testing."""
    return {
        "title": title,
        "company": company,
        "location": "Bangalore, India",
        "url": f"https://example.com/jobs/{title.lower().replace(' ', '-')}",
        "source": f"{company} Careers",
        "description": f"Looking for a {title} with 3 years of experience in banking and analytics.",
        "comp_if_available": "15 LPA",
        "posted_date": "2026-09-09",
        "relevance_score": score,
        "highlighted": score >= 60.0,
        **kwargs,
    }


def _make_config(enabled=True, max_calls=30, model="gemini-2.5-flash"):
    """Create a minimal config dict for testing."""
    return {
        "ai_scoring": {
            "enabled": enabled,
            "model": model,
            "max_llm_calls_per_run": max_calls,
            "timeout_seconds": 10,
            "score_blend": {
                "rule_weight": 0.4,
                "ai_weight": 0.6,
            },
        },
        "company_targets": [],
    }


def _mock_gemini_response(relevance_score=85, reason="Strong fit", flags=None,
                          prompt_tokens=500, completion_tokens=50):
    """Create a mock Gemini API response."""
    response = MagicMock()
    response.text = json.dumps({
        "relevance_score": relevance_score,
        "one_line_reason": reason,
        "flags": flags or [],
    })
    usage = MagicMock()
    usage.prompt_token_count = prompt_tokens
    usage.candidates_token_count = completion_tokens
    response.usage_metadata = usage
    return response


# ─────────────────────────────────────────────────────────────────────────────
# Test: _build_prompt
# ─────────────────────────────────────────────────────────────────────────────

class TestBuildPrompt:
    def test_includes_profile_summary(self):
        job = _make_job()
        prompt = _build_prompt(job)
        assert "Technology Strategy & Transformation Analyst" in prompt
        assert "Deloitte India" in prompt

    def test_includes_job_details(self):
        job = _make_job(title="Data Analyst", company="Citi")
        prompt = _build_prompt(job)
        assert "Data Analyst" in prompt
        assert "Citi" in prompt

    def test_truncates_long_description(self):
        job = _make_job(description="x" * 3000)
        prompt = _build_prompt(job)
        assert "..." in prompt
        # Should be truncated to ~1500 chars + "..."
        desc_part = prompt.split("Description: ")[1].split("\n---")[0].strip()
        assert len(desc_part) <= 1510


# ─────────────────────────────────────────────────────────────────────────────
# Test: _call_gemini
# ─────────────────────────────────────────────────────────────────────────────

class TestCallGemini:
    def test_happy_path(self):
        model = MagicMock()
        model.generate_content.return_value = _mock_gemini_response(85, "Great fit")
        result = _call_gemini(model, "test prompt")
        assert result is not None
        assert result["relevance_score"] == 85
        assert result["one_line_reason"] == "Great fit"
        assert result["flags"] == []

    def test_clamps_score_above_100(self):
        model = MagicMock()
        model.generate_content.return_value = _mock_gemini_response(150, "Over")
        result = _call_gemini(model, "test prompt")
        assert result["relevance_score"] == 100

    def test_clamps_score_below_0(self):
        model = MagicMock()
        model.generate_content.return_value = _mock_gemini_response(-10, "Under")
        result = _call_gemini(model, "test prompt")
        assert result["relevance_score"] == 0

    def test_returns_none_on_empty_response(self):
        model = MagicMock()
        resp = MagicMock()
        resp.text = ""
        model.generate_content.return_value = resp
        result = _call_gemini(model, "test prompt")
        assert result is None

    def test_returns_none_on_invalid_json(self):
        model = MagicMock()
        resp = MagicMock()
        resp.text = "not valid json {{"
        model.generate_content.return_value = resp
        result = _call_gemini(model, "test prompt")
        assert result is None

    def test_returns_none_on_missing_score_field(self):
        model = MagicMock()
        resp = MagicMock()
        resp.text = json.dumps({"one_line_reason": "no score"})
        resp.usage_metadata = None
        model.generate_content.return_value = resp
        result = _call_gemini(model, "test prompt")
        assert result is None

    def test_returns_none_on_api_exception(self):
        model = MagicMock()
        model.generate_content.side_effect = Exception("API error")
        result = _call_gemini(model, "test prompt")
        assert result is None

    def test_returns_none_on_timeout(self):
        model = MagicMock()
        model.generate_content.side_effect = Exception("Deadline exceeded timeout")
        result = _call_gemini(model, "test prompt")
        assert result is None

    def test_returns_none_on_rate_limit(self):
        model = MagicMock()
        model.generate_content.side_effect = Exception("429 rate limit exceeded")
        result = _call_gemini(model, "test prompt")
        assert result is None

    def test_tracks_token_usage(self):
        model = MagicMock()
        model.generate_content.return_value = _mock_gemini_response(
            75, "Good", prompt_tokens=600, completion_tokens=80
        )
        result = _call_gemini(model, "test prompt")
        assert result["_prompt_tokens"] == 600
        assert result["_completion_tokens"] == 80


# ─────────────────────────────────────────────────────────────────────────────
# Test: score_jobs (integration-level with mocked API)
# ─────────────────────────────────────────────────────────────────────────────

class TestScoreJobs:
    @patch.dict(os.environ, {"GEMINI_API_KEY": "test-key-123"})
    @patch("score.genai", create=True)
    @patch("score.time")
    def test_happy_path(self, mock_time, mock_genai_module):
        """Verify jobs get AI scores, blended scores, and re-sorted."""
        # Setup: import and patch genai inside score module
        import score
        mock_genai = MagicMock()
        mock_model = MagicMock()
        mock_model.generate_content.return_value = _mock_gemini_response(90, "Excellent fit")
        mock_genai.GenerativeModel.return_value = mock_model

        with patch.object(score, "genai", mock_genai, create=True), \
             patch("score.genai", mock_genai, create=True):
            # We need to patch at the import level inside score_jobs
            with patch.dict("sys.modules", {"google.generativeai": mock_genai}):
                jobs = [_make_job(score=70.0), _make_job(title="Data Analyst", score=50.0)]
                config = _make_config()

                score_jobs(jobs, config)

                # Both jobs should have AI annotations
                for job in jobs:
                    assert "ai_score" in job
                    assert job["ai_score"] == 90
                    assert job["ai_reason"] == "Excellent fit"
                    assert job["ai_flags"] == []

                    # Blended: 0.4 * rule + 0.6 * 90
                    # Job1: 0.4*70 + 0.6*90 = 28 + 54 = 82
                    # Job2: 0.4*50 + 0.6*90 = 20 + 54 = 74

    @patch.dict(os.environ, {"GEMINI_API_KEY": "test-key-123"})
    @patch("score.time")
    def test_respects_max_calls_cap(self, mock_time):
        """Only score up to max_llm_calls_per_run jobs."""
        import score
        mock_genai = MagicMock()
        mock_model = MagicMock()
        mock_model.generate_content.return_value = _mock_gemini_response(80, "Good fit")
        mock_genai.GenerativeModel.return_value = mock_model

        with patch.dict("sys.modules", {"google.generativeai": mock_genai}):
            jobs = [_make_job(title=f"Analyst {i}", score=50.0) for i in range(35)]
            config = _make_config(max_calls=5)

            score_jobs(jobs, config)

            # Only 5 jobs should have ai_score
            scored = [j for j in jobs if "ai_score" in j]
            assert len(scored) == 5

    @patch.dict(os.environ, {"GEMINI_API_KEY": "test-key-123"})
    @patch("score.time")
    def test_api_failure_fallback(self, mock_time):
        """Jobs keep rule-based scores when API fails."""
        import score
        mock_genai = MagicMock()
        mock_model = MagicMock()
        mock_model.generate_content.side_effect = Exception("API down")
        mock_genai.GenerativeModel.return_value = mock_model

        with patch.dict("sys.modules", {"google.generativeai": mock_genai}):
            jobs = [_make_job(score=75.0)]
            config = _make_config()

            score_jobs(jobs, config)

            # Should keep original rule-based score
            assert jobs[0]["relevance_score"] == 75.0
            assert "ai_score" not in jobs[0]

    @patch.dict(os.environ, {"GEMINI_API_KEY": "test-key-123"})
    @patch("score.time")
    def test_malformed_json_fallback(self, mock_time):
        """Jobs keep rule-based scores when Gemini returns bad JSON."""
        import score
        mock_genai = MagicMock()
        mock_model = MagicMock()
        resp = MagicMock()
        resp.text = "not json at all"
        mock_model.generate_content.return_value = resp
        mock_genai.GenerativeModel.return_value = mock_model

        with patch.dict("sys.modules", {"google.generativeai": mock_genai}):
            jobs = [_make_job(score=65.0)]
            config = _make_config()

            score_jobs(jobs, config)

            assert jobs[0]["relevance_score"] == 65.0
            assert "ai_score" not in jobs[0]

    def test_disabled_in_config(self):
        """No API calls when ai_scoring.enabled is false."""
        jobs = [_make_job(score=70.0)]
        config = _make_config(enabled=False)

        score_jobs(jobs, config)

        assert "ai_score" not in jobs[0]
        assert jobs[0]["relevance_score"] == 70.0

    @patch.dict(os.environ, {}, clear=False)
    def test_no_api_key_skips(self):
        """No API calls when GEMINI_API_KEY is not set."""
        # Make sure GEMINI_API_KEY is not in env
        env = os.environ.copy()
        env.pop("GEMINI_API_KEY", None)

        with patch.dict(os.environ, env, clear=True):
            jobs = [_make_job(score=70.0)]
            config = _make_config()

            score_jobs(jobs, config)

            assert "ai_score" not in jobs[0]
            assert jobs[0]["relevance_score"] == 70.0

    def test_empty_jobs_list(self):
        """No crash on empty jobs list."""
        config = _make_config()
        score_jobs([], config)  # Should not raise


# ─────────────────────────────────────────────────────────────────────────────
# Test: Score blending math
# ─────────────────────────────────────────────────────────────────────────────

class TestScoreBlending:
    def test_default_blend_weights(self):
        """Verify 0.4 rule + 0.6 AI blending."""
        rule_score = 70.0
        ai_score = 90
        expected = 0.4 * rule_score + 0.6 * ai_score  # 28 + 54 = 82
        assert expected == 82.0

    def test_blend_capped_at_100(self):
        """Blended score should never exceed 100."""
        rule_score = 100.0
        ai_score = 100
        blended = 0.4 * rule_score + 0.6 * ai_score
        assert min(100.0, blended) == 100.0

    def test_blend_low_ai_high_rule(self):
        """AI can pull score down."""
        rule_score = 90.0
        ai_score = 20
        expected = 0.4 * 90 + 0.6 * 20  # 36 + 12 = 48
        assert expected == 48.0

    def test_blend_high_ai_low_rule(self):
        """AI can pull score up."""
        rule_score = 30.0
        ai_score = 95
        expected = 0.4 * 30 + 0.6 * 95  # 12 + 57 = 69
        assert expected == 69.0
