"""
tests/test_lanes.py — Two resume lanes (A: AI consulting and FinOps,
B: Data / Business Analyst): rule-based tagging, Gemini two-lane
scoring (mocked), and the lane tag in notifications.
"""

import pytest
import json
import os
from unittest.mock import MagicMock, patch

import yaml

import score
from score import (
    DEFAULT_LANES, RESPONSE_SCHEMA, _build_prompt, _call_gemini, assign_rule_lanes,
    get_lanes, rule_lane_scores, score_jobs,
)
from notify import _format_job_html, _format_job_plain, lane_label


def _job(title, description="", score_=60.0):
    return {
        "title": title, "company": "Example", "location": "Bengaluru", "url": f"https://x/{title}",
        "source": "Example Careers", "description": description, "relevance_score": score_,
        "posted_date": "2026-12-15",
    }


def _config(**ai):
    with open("config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg["ai_scoring"].update({"timeout_seconds": 5, **ai})
    return cfg


def _gemini_resp(a, b, reason="fits"):
    r = MagicMock()
    r.text = json.dumps({"lane_a_score": a, "lane_b_score": b, "relevance_score": max(a, b),
                         "one_line_reason": reason, "flags": []})
    r.usage_metadata = None
    return r


class TestLaneConfig:
    def test_config_defines_both_lanes(self):
        lanes = get_lanes(_config())
        assert lanes["A"]["name"] == "AI consulting and FinOps"
        assert lanes["B"]["name"] == "Data / Business Analyst"
        assert lanes["A"]["summary"] and lanes["B"]["summary"]

    def test_defaults_when_config_missing(self):
        assert get_lanes({}) == {k: dict(v) for k, v in DEFAULT_LANES.items()}

    def test_partial_override_keeps_default_keywords(self):
        lanes = get_lanes({"resume_lanes": {"A": {"summary": "my resume"}}})
        assert lanes["A"]["summary"] == "my resume"
        assert lanes["A"]["keywords"] == DEFAULT_LANES["A"]["keywords"]


class TestRuleLanes:
    def test_ai_title_goes_to_lane_a(self):
        jobs = [_job("GenAI Consultant", "Build LLM solutions for clients")]
        assign_rule_lanes(jobs, _config())
        assert jobs[0]["lane"] == "A"
        assert jobs[0]["lane_name"] == "AI consulting and FinOps"

    def test_finops_title_goes_to_lane_a(self):
        jobs = [_job("FinOps Analyst", "AWS and GCP cloud cost optimization, showback")]
        assign_rule_lanes(jobs, _config())
        assert jobs[0]["lane"] == "A"

    @pytest.mark.parametrize("title,desc", [
        ("Business Analyst", "requirements gathering, BRD and UAT"),
        ("Data Analyst", "SQL, Power BI dashboards"),
        ("Senior Business Analyst - Credit Risk", "analytics and reporting"),
    ])
    def test_data_and_business_analyst_go_to_lane_b(self, title, desc):
        jobs = [_job(title, desc)]
        assign_rule_lanes(jobs, _config())
        assert jobs[0]["lane"] == "B"

    def test_title_weighs_more_than_description(self):
        hits = rule_lane_scores(_job("AI Consultant", "aws billing"), get_lanes({}))
        assert hits["A"] > hits["B"]

    def test_ai_word_boundary(self):
        # "ai" must not match inside "maintain" / "email"
        hits = rule_lane_scores(_job("Data Analyst", "maintain email reports"), get_lanes({}))
        assert hits["A"] == 0

    def test_no_signal_leaves_lane_empty(self):
        jobs = [_job("Operations Coordinator", "general office duties")]
        assign_rule_lanes(jobs, _config())
        assert jobs[0]["lane"] is None
        assert lane_label(jobs[0]) == ""

    def test_applied_even_when_ai_disabled(self):
        jobs = [_job("FinOps Analyst")]
        score_jobs(jobs, _config(enabled=False))
        assert jobs[0]["lane"] == "A"
        assert "ai_score" not in jobs[0]


class TestGeminiTwoLane:
    def test_prompt_contains_both_lanes(self):
        prompt = _build_prompt(_job("AI Consultant"), get_lanes(_config()))
        assert "Lane A (AI consulting and FinOps)" in prompt
        assert "Lane B (Data / Business Analyst)" in prompt
        assert "lane_a_score" in prompt and "lane_b_score" in prompt

    def test_schema_requires_lane_scores(self):
        assert {"lane_a_score", "lane_b_score"} <= set(RESPONSE_SCHEMA["required"])

    def test_call_gemini_clamps_and_takes_max(self):
        model = MagicMock()
        model.generate_content.return_value = _gemini_resp(140, -5)
        result = _call_gemini(model, "p")
        assert result["lane_a_score"] == 100
        assert result["lane_b_score"] == 0
        assert result["relevance_score"] == 100

    @patch.dict(os.environ, {"GEMINI_API_KEY": "k"})
    @patch("score.time")
    def test_ai_lane_overrides_rule_lane(self, _time):
        genai = MagicMock()
        genai.GenerativeModel.return_value.generate_content.return_value = _gemini_resp(35, 88, "FinOps-heavy")
        with patch.object(score, "genai", genai), patch.object(score, "_GENAI_AVAILABLE", True):
            # Title says AI (rule → A), but Gemini judges it a FinOps role
            jobs = [_job("AI Consultant", "cloud cost", score_=50.0)]
            score_jobs(jobs, _config())
        job = jobs[0]
        assert job["lane"] == "B"
        assert job["ai_lane_scores"] == {"A": 35, "B": 88}
        assert job["ai_score"] == 88
        assert job["relevance_score"] == 0.4 * 50.0 + 0.6 * 88
        assert lane_label(job) == "Lane B · Data / Business Analyst (A 35 / B 88)"

    @patch.dict(os.environ, {"GEMINI_API_KEY": "k"})
    @patch("score.time")
    def test_old_style_response_keeps_rule_lane(self, _time):
        genai = MagicMock()
        r = MagicMock()
        r.text = json.dumps({"relevance_score": 70, "one_line_reason": "ok", "flags": []})
        r.usage_metadata = None
        genai.GenerativeModel.return_value.generate_content.return_value = r
        with patch.object(score, "genai", genai), patch.object(score, "_GENAI_AVAILABLE", True):
            jobs = [_job("GenAI Consultant")]
            score_jobs(jobs, _config())
        assert jobs[0]["lane"] == "A"
        assert "ai_lane_scores" not in jobs[0]


class TestNotifyLaneTag:
    def test_html_and_plain_show_lane(self):
        job = _job("FinOps Analyst")
        job.update(lane="B", lane_name="Data / Business Analyst", ai_lane_scores={"A": 20, "B": 90})
        html = _format_job_html(job)
        assert "🎯 Lane B · Data / Business Analyst (A 20 / B 90)" in html
        assert "🎯 Lane B" in _format_job_plain(job)

    def test_untagged_job_has_no_lane_line(self):
        assert "🎯" not in _format_job_html(_job("Business Analyst"))
