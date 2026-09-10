# tests/test_filter.py — Unit tests for filter.py

import sys
import os

# Ensure the project root is on the path
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest
from datetime import datetime, timezone, timedelta
from filter import (
    apply_filters,
    url_hash,
    _matches_keyword,
    _matches_location,
    _matches_excluded,
    _parse_comp_inr_lpa,
    _check_experience,
    parse_job_date,
)


# ─────────────────────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────────────────────

def make_job(**overrides) -> dict:
    """Create a minimal valid job dict."""
    base = {
        "title": "Data Analyst",
        "company": "Acme Corp",
        "location": "Remote",
        "url": "https://example.com/jobs/1",
        "posted_date": datetime.now(timezone.utc).isoformat(),
        "source": "TestSource",
        "comp_if_available": None,
    }
    base.update(overrides)
    return base


SAMPLE_CONFIG = {
    "filters": {
        "title_keywords": ["Business Analyst", "Data Analyst", "Product Analyst"],
        "exclude_title_keywords": ["Senior Manager", "Director", "VP"],
        "locations": ["Remote", "India", "Gurgaon", "Germany"],
        "max_age_days": 7,
        "comp_floor_lpa": 20,
    }
}


# ─────────────────────────────────────────────────────────────────────────────
# url_hash tests
# ─────────────────────────────────────────────────────────────────────────────

class TestUrlHash:
    def test_same_url_same_hash(self):
        assert url_hash("https://example.com/jobs/1") == url_hash("https://example.com/jobs/1")

    def test_different_urls_different_hash(self):
        assert url_hash("https://example.com/jobs/1") != url_hash("https://example.com/jobs/2")

    def test_case_insensitive(self):
        assert url_hash("HTTPS://EXAMPLE.COM/JOBS/1") == url_hash("https://example.com/jobs/1")

    def test_strips_whitespace(self):
        assert url_hash("  https://example.com/jobs/1  ") == url_hash("https://example.com/jobs/1")

    def test_returns_32_chars(self):
        h = url_hash("https://example.com")
        assert len(h) == 32


# ─────────────────────────────────────────────────────────────────────────────
# Keyword matching tests
# ─────────────────────────────────────────────────────────────────────────────

class TestKeywordMatching:
    def test_exact_match(self):
        assert _matches_keyword("Data Analyst", ["Data Analyst"])

    def test_case_insensitive(self):
        assert _matches_keyword("data analyst", ["Data Analyst"])
        assert _matches_keyword("DATA ANALYST", ["data analyst"])

    def test_partial_match(self):
        assert _matches_keyword("Senior Data Analyst", ["Data Analyst"])

    def test_no_match(self):
        assert not _matches_keyword("Software Engineer", ["Data Analyst", "Business Analyst"])

    def test_multiple_keywords_first_matches(self):
        # "Senior Business Analyst" contains "Business Analyst" — should match
        assert _matches_keyword("Senior Business Analyst", ["Business Analyst", "Data Analyst"])

    def test_empty_keywords_no_match(self):
        # Empty keyword list → no keywords to match → returns False
        assert not _matches_keyword("Data Analyst", [])


# ─────────────────────────────────────────────────────────────────────────────
# Location matching tests
# ─────────────────────────────────────────────────────────────────────────────

class TestLocationMatching:
    def test_remote_match(self):
        assert _matches_location("Remote", ["Remote", "India"])

    def test_india_match(self):
        assert _matches_location("Gurgaon, India", ["India", "Gurgaon"])

    def test_germany_match(self):
        assert _matches_location("Berlin, Germany", ["Germany"])

    def test_case_insensitive(self):
        assert _matches_location("remote", ["Remote"])

    def test_no_match(self):
        assert not _matches_location("São Paulo, Brazil", ["Remote", "India", "Germany"])

    def test_partial_location_string(self):
        assert _matches_location("Gurugram (NCR)", ["Gurgaon", "NCR"])


# ─────────────────────────────────────────────────────────────────────────────
# Comp parsing tests
# ─────────────────────────────────────────────────────────────────────────────

class TestCompParsing:
    def test_usd_annual(self):
        lpa = _parse_comp_inr_lpa("$80,000 – $100,000 USD/yr")
        assert lpa is not None
        # $80k * 83 INR / 100,000 = 66.4 LPA
        assert 60 < lpa < 70

    def test_inr_lpa(self):
        lpa = _parse_comp_inr_lpa("25 LPA")
        assert lpa == 25.0

    def test_none_input(self):
        assert _parse_comp_inr_lpa(None) is None

    def test_empty_string(self):
        assert _parse_comp_inr_lpa("") is None

    def test_no_numbers(self):
        assert _parse_comp_inr_lpa("Competitive salary") is None

    def test_eur_annual(self):
        lpa = _parse_comp_inr_lpa("€60,000 EUR")
        assert lpa is not None
        # €60k * 90 / 100,000 = 54 LPA
        assert 50 < lpa < 58


# ─────────────────────────────────────────────────────────────────────────────
# apply_filters integration tests
# ─────────────────────────────────────────────────────────────────────────────

class TestApplyFilters:
    def test_passes_valid_job(self):
        jobs = [make_job()]
        result = apply_filters(jobs, SAMPLE_CONFIG, seen_hashes=set())
        assert len(result) == 1

    def test_filters_wrong_keyword(self):
        jobs = [make_job(title="Software Engineer")]
        result = apply_filters(jobs, SAMPLE_CONFIG, seen_hashes=set())
        assert len(result) == 0

    def test_filters_excluded_title(self):
        jobs = [make_job(title="VP of Data Analytics")]
        result = apply_filters(jobs, SAMPLE_CONFIG, seen_hashes=set())
        assert len(result) == 0

    def test_filters_wrong_location(self):
        jobs = [make_job(location="São Paulo, Brazil")]
        result = apply_filters(jobs, SAMPLE_CONFIG, seen_hashes=set())
        assert len(result) == 0

    def test_filters_too_old(self):
        old_date = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        jobs = [make_job(posted_date=old_date)]
        result = apply_filters(jobs, SAMPLE_CONFIG, seen_hashes=set())
        assert len(result) == 0

    def test_filters_duplicate(self):
        job = make_job()
        h = url_hash(job["url"])
        result = apply_filters([job], SAMPLE_CONFIG, seen_hashes={h})
        assert len(result) == 0

    def test_url_hash_added_to_job(self):
        jobs = [make_job()]
        result = apply_filters(jobs, SAMPLE_CONFIG, seen_hashes=set())
        assert "url_hash" in result[0]
        assert len(result[0]["url_hash"]) == 32

    def test_comp_flagged_when_above_floor(self):
        jobs = [make_job(comp_if_available="$100,000 USD/yr")]
        result = apply_filters(jobs, SAMPLE_CONFIG, seen_hashes=set())
        assert len(result) == 1
        assert result[0]["comp_flagged"] is True

    def test_comp_not_flagged_when_below_floor(self):
        # $10k USD = ~8.3 LPA — below 20 LPA floor
        jobs = [make_job(comp_if_available="$10,000 USD/yr")]
        result = apply_filters(jobs, SAMPLE_CONFIG, seen_hashes=set())
        assert len(result) == 1
        assert result[0]["comp_flagged"] is False

    def test_comp_not_flagged_when_unlisted(self):
        jobs = [make_job(comp_if_available=None)]
        result = apply_filters(jobs, SAMPLE_CONFIG, seen_hashes=set())
        assert len(result) == 1
        assert result[0]["comp_flagged"] is False

    def test_no_title_filtered_out(self):
        jobs = [make_job(title="")]
        result = apply_filters(jobs, SAMPLE_CONFIG, seen_hashes=set())
        assert len(result) == 0

    def test_no_url_filtered_out(self):
        jobs = [make_job(url="")]
        result = apply_filters(jobs, SAMPLE_CONFIG, seen_hashes=set())
        assert len(result) == 0

    def test_multiple_jobs_partial_pass(self):
        jobs = [
            make_job(title="Data Analyst", url="https://example.com/1"),
            make_job(title="Software Engineer", url="https://example.com/2"),  # keyword miss
            make_job(title="Business Analyst", url="https://example.com/3"),
        ]
        result = apply_filters(jobs, SAMPLE_CONFIG, seen_hashes=set())
        assert len(result) == 2
        titles = {j["title"] for j in result}
        assert titles == {"Data Analyst", "Business Analyst"}

    def test_no_keywords_in_config_passes_all(self):
        config_no_kw = {"filters": {"title_keywords": [], "locations": [], "max_age_days": 7}}
        jobs = [make_job(title="Anything")]
        result = apply_filters(jobs, config_no_kw, seen_hashes=set())
        assert len(result) == 1

    def test_filters_workday_30_plus_days_ago(self):
        # Workday format "Posted 30+ Days Ago" must be rejected when max_age_days = 7
        job = make_job(posted_date="Posted 30+ Days Ago")
        result = apply_filters([job], SAMPLE_CONFIG, seen_hashes=set())
        assert len(result) == 0

    def test_passes_workday_posted_yesterday(self):
        job = make_job(posted_date="Posted Yesterday")
        result = apply_filters([job], SAMPLE_CONFIG, seen_hashes=set())
        assert len(result) == 1

    def test_filters_too_senior_experience_requirement(self):
        # 5+ years, 6-10 years, minimum 5 years must be rejected for ~3 YOE
        job = make_job(description="Requires minimum 6 years of experience in data platforms.")
        result = apply_filters([job], SAMPLE_CONFIG, seen_hashes=set())
        assert len(result) == 0

    def test_filters_leadership_title_cues(self):
        job_lead = make_job(title="Lead Data Analyst")
        job_principal = make_job(title="Principal Business Analyst")
        job_mgr = make_job(title="Project Manager - Analytics")
        result = apply_filters([job_lead, job_principal, job_mgr], SAMPLE_CONFIG, seen_hashes=set())
        assert len(result) == 0

    def test_filters_entry_level_intern_cues(self):
        job_intern = make_job(title="Data Analyst Intern")
        job_fresher = make_job(description="Looking for freshers with 0-1 years exp.")
        result = apply_filters([job_intern, job_fresher], SAMPLE_CONFIG, seen_hashes=set())
        assert len(result) == 0


# ─────────────────────────────────────────────────────────────────────────────
# parse_job_date unit tests
# ─────────────────────────────────────────────────────────────────────────────

class TestParseJobDate:
    def test_relative_today(self):
        now = datetime(2026, 9, 10, 12, 0, 0, tzinfo=timezone.utc)
        dt = parse_job_date("Posted Today", now=now)
        assert dt == now

    def test_relative_yesterday(self):
        now = datetime(2026, 9, 10, 12, 0, 0, tzinfo=timezone.utc)
        dt = parse_job_date("Posted Yesterday", now=now)
        assert dt == now - timedelta(days=1)

    def test_relative_30_plus_days(self):
        now = datetime(2026, 9, 10, 12, 0, 0, tzinfo=timezone.utc)
        dt = parse_job_date("Posted 30+ Days Ago", now=now)
        assert dt == now - timedelta(days=35)

    def test_relative_days_ago(self):
        now = datetime(2026, 9, 10, 12, 0, 0, tzinfo=timezone.utc)
        dt = parse_job_date("Posted 4 Days Ago", now=now)
        assert dt == now - timedelta(days=4)

    def test_iso_string(self):
        dt = parse_job_date("2026-09-08T10:00:00Z")
        assert dt is not None
        assert dt.year == 2026
        assert dt.month == 9
        assert dt.day == 8

    def test_epoch_milliseconds(self):
        # 1725880000000 ms
        dt = parse_job_date(1725880000000)
        assert dt is not None
        assert dt.tzinfo == timezone.utc

    def test_invalid_date(self):
        assert parse_job_date("not-a-real-date-string") is None
        assert parse_job_date(None) is None
        assert parse_job_date("") is None


# ─────────────────────────────────────────────────────────────────────────────
# _check_experience unit tests
# ─────────────────────────────────────────────────────────────────────────────

class TestCheckExperience:
    def test_accepts_sweet_spot(self):
        assert _check_experience("Technical Consultant", "Requires 2-4 years experience in SQL and Python.")
        assert _check_experience("Solutions Consultant", "3-5 years of industry experience.")
        assert _check_experience("Business Analyst II", "3+ years of relevant experience.")

    def test_rejects_overly_senior_years(self):
        assert not _check_experience("Technical Consultant", "Requires 5+ years of experience.")
        assert not _check_experience("Data Analyst", "Candidate must have 6 to 9 years of experience.")
        assert not _check_experience("Solutions Consultant", "Minimum 6 years of experience required.")
        assert not _check_experience("Analytics Consultant", "8+ years in management consulting.")

    def test_rejects_senior_title_cues(self):
        assert not _check_experience("Lead Technical Consultant", "General description.")
        assert not _check_experience("Principal Consultant", "General description.")
        assert not _check_experience("Solutions Architect", "General description.")
        assert not _check_experience("Consulting Manager", "General description.")
        assert not _check_experience("Director of Analytics", "General description.")
        assert not _check_experience("VP of Product", "General description.")

    def test_rejects_entry_level(self):
        assert not _check_experience("Technical Consultant Intern", "Learn data pipelines.")
        assert not _check_experience("Junior Data Analyst", "Entry level role.")
        assert not _check_experience("Business Analyst", "0-1 years experience required.")
        assert not _check_experience("Data Analyst", "Fresher candidates welcome.")


# ─────────────────────────────────────────────────────────────────────────────
# _matches_excluded word boundary unit tests
# ─────────────────────────────────────────────────────────────────────────────

class TestMatchesExcludedWordBoundaries:
    def test_matches_exact_discrete_keyword(self):
        assert _matches_excluded("VP of Analytics", ["VP", "Director"])
        assert _matches_excluded("Management Consultant", ["Management Consultant", "Business Consultant"])

    def test_does_not_collide_on_substring(self):
        # "vp" should NOT match "development"
        assert not _matches_excluded("Development Analyst", ["VP"])
        # "intern" should NOT match "internal"
        assert not _matches_excluded("Internal Auditor", ["Intern"])
        # "lead" should NOT match "pleadings"
        assert not _matches_excluded("Pleadings Analyst", ["Lead"])
        # "Business Consultant" should NOT match "Business Analyst"
        assert not _matches_excluded("Business Analyst", ["Business Consultant"])

