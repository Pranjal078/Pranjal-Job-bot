"""
tests/test_ranking.py — Unit tests for relevance-ranking and visual highlighting layer.
"""

import sys
import os
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest
from filter import score_relevance, apply_filters


CONFIG = {
    "filters": {
        "title_keywords": ["Business Analyst", "Product Analyst", "Analytics Consultant", "Data Analyst", "Analyst"],
        "locations": ["India", "Remote", "Gurgaon"],
        "max_age_days": 7,
        "target_experience_years": 3,
        "comp_floor_lpa": 10,
    },
    "company_targets": [
        {"name": "Wells Fargo", "enabled": True},
        {"name": "American Express", "enabled": True},
        {"name": "PhonePe", "enabled": True},
        {"name": "Mastercard", "enabled": True},
    ],
}


class TestRelevanceScoring:
    def test_top_tier_match_score(self):
        # Target title + target company + ~3 YOE + banking/fintech domain + comp flag
        job = {
            "title": "Business Analyst II",
            "company": "Wells Fargo",
            "description": "Looking for a Business Analyst with 3 years experience in commercial banking and payments.",
            "source": "Wells Fargo Careers",
            "comp_flagged": True,
        }
        score = score_relevance(job, CONFIG)
        # 35 (title) + 25 (YOE/title_mid) + 25 (company) + 10 (domain) + 5 (comp) = 100
        assert score >= 90.0

    def test_product_analyst_fintech_score(self):
        job = {
            "title": "Product Analyst",
            "company": "PhonePe",
            "description": "2-4 years of experience working with UPI and payments data.",
            "source": "PhonePe Careers",
            "comp_flagged": False,
        }
        score = score_relevance(job, CONFIG)
        # 35 (title) + 25 (2-4 yrs) + 25 (company) + 10 (payments) = 95
        assert score >= 85.0

    def test_generic_analyst_lower_score(self):
        job = {
            "title": "Operations Analyst",
            "company": "General Corp",
            "description": "Support daily office operations.",
            "source": "RemoteOK",
            "comp_flagged": False,
        }
        score = score_relevance(job, CONFIG)
        # 20 (tier 2 title) + 15 (standard unmentioned exp) + 10 (company) = 45
        assert score < 60.0

    def test_junior_score_penalty(self):
        job = {
            "title": "Junior Analyst",
            "company": "Small Firm",
            "description": "Requires 0-1 year experience.",
            "source": "JobBoard",
            "comp_flagged": False,
        }
        score = score_relevance(job, CONFIG)
        # 10 (analyst) + 5 (junior) + 10 (company) = 25
        assert score <= 30.0

    def test_technical_consulting_role_top_score(self):
        job = {
            "title": "Technical Consultant II",
            "company": "PwC",
            "description": "Looking for a Technical Consultant with 3 years experience in cloud and analytics solutions.",
            "source": "PwC Careers",
            "comp_flagged": True,
        }
        score = score_relevance(job, CONFIG)
        # 35 (title) + 25 (consultant ii / 3 yrs) + 25 (PwC) + 10 (solutions/analytics) + 5 (comp) = 100
        assert score >= 95.0

    def test_solutions_consultant_score(self):
        job = {
            "title": "Solutions Consultant",
            "company": "Booz Allen Hamilton",
            "description": "2-4 years experience in technical consulting and implementation.",
            "source": "Booz Allen Hamilton Careers",
            "comp_flagged": False,
        }
        score = score_relevance(job, CONFIG)
        # 35 (title) + 25 (2-4 yrs) + 25 (Booz Allen) + 10 (technical consulting) = 95
        assert score >= 90.0

    def test_business_consulting_not_tier1(self):
        # Business consulting titles should NOT receive Tier 1 (+35) title score
        job = {
            "title": "Management Consultant",
            "company": "Generic Firm",
            "description": "Corporate strategy and transformation.",
            "source": "Platform",
            "comp_flagged": False,
        }
        score = score_relevance(job, CONFIG)
        assert score < 60.0


class TestRelevanceRankingInApplyFilters:
    def test_apply_filters_sorts_descending_by_relevance(self):
        jobs = [
            {
                "title": "Data Analyst",
                "company": "Generic Firm",
                "location": "India",
                "url": "https://example.com/job1",
                "posted_date": datetime.now(timezone.utc).isoformat(),
                "source": "Indeed",
                "description": "Standard data analyst role.",
            },
            {
                "title": "Business Analyst II",
                "company": "Wells Fargo",
                "location": "India",
                "url": "https://example.com/job2",
                "posted_date": datetime.now(timezone.utc).isoformat(),
                "source": "Wells Fargo Careers",
                "description": "3 years experience in banking and risk analytics.",
            },
            {
                "title": "Analyst",
                "company": "Mid Firm",
                "location": "India",
                "url": "https://example.com/job3",
                "posted_date": datetime.now(timezone.utc).isoformat(),
                "source": "RemoteOK",
                "description": "General reporting analyst.",
            },
        ]

        passed = apply_filters(jobs, CONFIG, seen_hashes=set(), check_live_urls=False)
        assert len(passed) == 3

        # The highest scoring job (Wells Fargo BA II) must be first
        assert passed[0]["title"] == "Business Analyst II"
        assert passed[0]["company"] == "Wells Fargo"
        assert passed[0]["highlighted"] is True
        assert passed[0]["relevance_score"] > passed[1]["relevance_score"]
        assert passed[1]["relevance_score"] >= passed[2]["relevance_score"]
