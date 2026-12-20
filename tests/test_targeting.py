"""
tests/test_targeting.py — AI titles, the 1-4 year experience rule, and the
six-metro + Remote-India location rules from config.yaml.
"""

from datetime import datetime, timezone

import pytest
import yaml

from filter import _check_experience, _matches_location, apply_filters, experience_range, score_relevance


@pytest.fixture(scope="module")
def config():
    with open("config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _job(title="AI Consultant", location="Gurugram, Haryana", description="2-5 years experience", **kw):
    return {
        "title": title,
        "company": "Example Co",
        "location": location,
        "url": f"https://example.com/{title}-{location}".replace(" ", "-"),
        "posted_date": datetime.now(timezone.utc).isoformat(),
        "source": "Example Careers",
        "description": description,
        **kw,
    }


class TestConfigValues:
    def test_ai_titles_added(self, config):
        titles = config["filters"]["title_keywords"]
        for t in ("AI Consultant", "GenAI Consultant", "AI Solutions Analyst", "AI Business Analyst"):
            assert t in titles

    def test_experience_band(self, config):
        assert experience_range(config["filters"]) == (1, 4)
        assert config["experience"]["core_range"] == [1, 4]

    def test_locations_only_target_cities(self, config):
        locs = [l.lower() for l in config["filters"]["locations"]]
        for dropped in ("kolkata", "india", "remote"):
            assert dropped not in locs
        for kept in ("gurugram", "delhi", "ncr", "bengaluru", "bangalore", "mumbai", "hyderabad",
                     "pune", "chennai"):
            assert kept in locs
        assert config["filters"]["remote_countries"] == ["India"]

    def test_naukri_email_source_on_and_api_source_gone(self, config):
        assert config["sources"]["naukri_email"] is True
        assert "naukri" not in config["sources"]


class TestLocation:
    @pytest.mark.parametrize("loc", [
        "Gurugram, Haryana, India", "Gurgaon", "New Delhi", "Delhi NCR", "Noida, Uttar Pradesh",
        "Bengaluru, Karnataka", "Bangalore", "Remote, India", "India (Remote)", "Remote - IN, India",
        "Mumbai, Maharashtra", "Hyderabad", "Pune", "Chennai",
    ])
    def test_accepted(self, config, loc):
        f = config["filters"]
        assert _matches_location(loc, f["locations"], f["remote_countries"])

    @pytest.mark.parametrize("loc", [
        "Kolkata", "India",
        "Remote", "Remote - US", "Remote, Germany", "Worldwide", "Not specified",
    ])
    def test_rejected(self, config, loc):
        f = config["filters"]
        assert not _matches_location(loc, f["locations"], f["remote_countries"])

    def test_without_remote_countries_behaves_as_before(self):
        assert _matches_location("Remote", ["Remote", "India"])
        assert not _matches_location("Remote", ["India"])


class TestExperienceBand:
    @pytest.mark.parametrize("text", [
        "Requires 2-5 years of experience.",
        "5+ years of experience in analytics.",
        "Minimum 5 years experience.",
        "1-3 years experience.",
        "3+ yrs of consulting.",
        "4 to 7 years experience.",
        "No years mentioned.",
    ])
    def test_inside_band(self, text):
        assert _check_experience("AI Consultant", text, min_years=2, max_years=5)

    @pytest.mark.parametrize("text", [
        "6+ years of experience.",
        "Minimum 7 years of experience.",
        "8-12 years experience.",
        "6 to 9 years in consulting.",
        "0-1 years experience.",
        "0-2 years experience.",
        "Fresher candidates welcome.",
    ])
    def test_outside_band(self, text):
        assert not _check_experience("AI Consultant", text, min_years=2, max_years=5)

    def test_default_band_matches_old_behaviour(self):
        # Without a configured band, target 3 → band 2-4: 5+ is still too senior
        assert not _check_experience("Technical Consultant", "Requires 5+ years of experience.")
        assert _check_experience("Technical Consultant", "Requires 2-4 years experience.")

    def test_apply_filters_uses_config_band(self, config):
        core = _job(description="2-4 years of experience in GenAI")
        stretch = _job(title="GenAI Consultant", description="3-6 years of experience")
        too_senior = _job(title="AI Business Analyst", description="5+ years of experience")
        fresher = _job(title="AI Solutions Analyst", description="0-2 years experience")
        passed = apply_filters([core, stretch, too_senior, fresher], config, seen_hashes=set(), check_live_urls=False)
        assert {j["title"]: j["exp_bucket"] for j in passed} == {"AI Consultant": "core", "GenAI Consultant": "stretch"}


class TestApplyFiltersTargets:
    @pytest.mark.parametrize("title", ["AI Consultant", "GenAI Consultant", "Gen AI Consultant",
                                       "AI Solutions Analyst", "AI Business Analyst"])
    def test_ai_titles_pass(self, config, title):
        passed = apply_filters([_job(title=title)], config, seen_hashes=set(), check_live_urls=False)
        assert len(passed) == 1

    def test_dropped_cities_and_foreign_remote_filtered(self, config):
        jobs = [
            _job(location="Kolkata"),
            _job(location="Hyderabad, India"),
            _job(location="Remote - US"),
            _job(location="Remote, India"),
            _job(location="Bengaluru"),
        ]
        passed = apply_filters(jobs, config, seen_hashes=set(), check_live_urls=False)
        assert sorted(j["location"] for j in passed) == ["Bengaluru", "Hyderabad, India", "Remote, India"]

    def test_location_weights_put_bengaluru_first(self, config):
        jobs = [_job(location="Pune"), _job(location="Bengaluru"), _job(location="Gurugram")]
        passed = apply_filters(jobs, config, seen_hashes=set(), check_live_urls=False)
        weights = {j["city"]: j["location_weight"] for j in passed}
        assert weights["Bengaluru"] == 1.0
        assert weights["Bengaluru"] > weights["Delhi NCR"] > weights["Pune"]

    def test_ai_titles_are_tier1_in_rule_score(self, config):
        job = _job(title="AI Solutions Analyst", description="3-5 years experience")
        generic = _job(title="Reporting Analyst", description="3-5 years experience")
        assert score_relevance(job, config) - score_relevance(generic, config) >= 25
