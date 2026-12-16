"""
tests/test_naukri_email.py — Naukri job-alert / recruiter email parsing (Gmail),
and checks that the old Naukri internal-API fetcher is gone.
"""

import importlib
from unittest.mock import patch
from urllib.parse import quote

import pytest

from fetch import naukri_email
from fetch.naukri_email import _canonical_job, _parse_naukri_email, NAUKRI_QUERY, SOURCE_NAME
from tests.email_fixtures import make_raw_email, make_gmail_service


ALERT_HTML = """
<html><body>
<table>
  <tr><td>
    <a href="https://www.naukri.com/job-listings-ai-consultant-acme-analytics-gurugram-3-to-5-years-141226001122?src=jobalert">AI Consultant</a>
    <div>Acme Analytics</div>
    <div>3-5 Yrs</div>
    <div>Gurugram</div>
    <div>12-18 Lacs PA</div>
    <a href="https://www.naukri.com/job-listings-ai-consultant-acme-analytics-gurugram-3-to-5-years-141226001122">Apply</a>
  </td></tr>
  <tr><td>
    <a href="https://click.naukri.com/r?u={redirect}">FinOps Analyst</a>
    <div>CloudCo</div>
    <div>2-4 Yrs</div>
    <div>Bengaluru</div>
    <div>Not disclosed</div>
  </td></tr>
</table>
<a href="https://www.naukri.com/mnjuser/profile">Update profile</a>
</body></html>
""".replace(
    "{redirect}",
    quote("https://www.naukri.com/job-listings-finops-analyst-cloudco-bengaluru-2-to-4-years-141226009988?x=1", safe=""),
)


class TestCanonicalJob:
    def test_direct_link(self):
        job_id, slug, url = _canonical_job(
            "https://www.naukri.com/job-listings-business-analyst-xyz-noida-2-to-5-years-120624012345?src=alert"
        )
        assert job_id == "120624012345"
        assert url == "https://www.naukri.com/job-listings-business-analyst-xyz-noida-2-to-5-years-120624012345"

    def test_url_encoded_redirect(self):
        inner = quote("https://www.naukri.com/job-listings-data-analyst-abc-bengaluru-3-to-6-years-555666777888", safe="")
        parsed = _canonical_job(f"https://click.naukri.com/track?target={inner}")
        assert parsed is not None
        assert parsed[0] == "555666777888"

    def test_non_job_link(self):
        assert _canonical_job("https://www.naukri.com/mnjuser/profile") is None


class TestParseAlertEmail:
    def test_parses_job_cards(self):
        raw = make_raw_email("Jobs matching your profile", html=ALERT_HTML)
        jobs = _parse_naukri_email(raw, message_id="m1")
        assert len(jobs) == 2

        ai = jobs[0]
        assert ai["title"] == "AI Consultant"
        assert ai["company"] == "Acme Analytics"
        assert ai["location"] == "Gurugram"
        assert ai["url"].endswith("-141226001122")
        assert "?" not in ai["url"]
        assert ai["comp_if_available"] == "12-18 Lacs PA"
        assert "3-5 Yrs" in ai["description"]
        assert ai["source"] == SOURCE_NAME
        assert ai["posted_date"].startswith("2026-12-14")

        finops = jobs[1]
        assert finops["title"] == "FinOps Analyst"
        assert finops["company"] == "CloudCo"
        assert finops["location"] == "Bengaluru"
        assert finops["comp_if_available"] is None  # "Not disclosed"

    def test_location_falls_back_to_slug(self):
        html = """<a href="https://www.naukri.com/job-listings-genai-consultant-foo-bengaluru-2-to-5-years-111222333444">GenAI Consultant</a>"""
        jobs = _parse_naukri_email(make_raw_email("New jobs", html=html), message_id="m2")
        assert jobs[0]["location"] == "Bengaluru"
        assert "2-5 Yrs" in jobs[0]["description"]

    def test_recruiter_mail_without_job_link(self):
        raw = make_raw_email(
            "Opportunity for AI Business Analyst at Zeta Corp",
            text="Hi, we are hiring an AI Business Analyst in Gurugram. 2-5 years experience required.",
            sender="Recruiter via Naukri <recruiter@naukri.com>",
        )
        jobs = _parse_naukri_email(raw, message_id="abc123")
        assert len(jobs) == 1
        job = jobs[0]
        assert job["title"] == "Opportunity for AI Business Analyst at Zeta Corp"
        assert job["company"] == "Zeta Corp"
        assert job["location"] == "Gurugram"
        assert job["url"] == "https://mail.google.com/mail/u/0/#all/abc123"
        assert "2-5 years" in job["description"]

    def test_recruiter_mail_with_job_link_parsed_as_card(self):
        html = """<p>Hi, please check this role:</p>
        <a href="https://www.naukri.com/job-listings-ai-solutions-analyst-q-gurugram-2-to-5-years-999888777666">AI Solutions Analyst</a>"""
        jobs = _parse_naukri_email(make_raw_email("Recruiter wants to connect", html=html), message_id="r1")
        assert len(jobs) == 1
        assert jobs[0]["url"].endswith("999888777666")


class TestFetch:
    def test_query_reads_naukri_mail_but_not_applications(self):
        assert "from:naukri.com" in NAUKRI_QUERY
        assert "-subject:(applied OR application" in NAUKRI_QUERY

    def test_fetch_dedupes_across_emails(self):
        raw = make_raw_email("Jobs matching your profile", html=ALERT_HTML)
        service = make_gmail_service({"a": raw, "b": raw})
        with patch.object(naukri_email, "get_gmail_service", return_value=service):
            jobs = naukri_email.fetch({"filters": {"locations": ["Gurugram"]}})
        assert len(jobs) == 2
        q = service.users.return_value.messages.return_value.list.call_args.kwargs["q"]
        assert q == NAUKRI_QUERY

    def test_fetch_without_token_returns_empty(self):
        with patch.object(naukri_email, "get_gmail_service", return_value=None):
            assert naukri_email.fetch({}) == []

    def test_fetch_gmail_error_returns_empty(self):
        with patch.object(naukri_email, "get_gmail_service", side_effect=RuntimeError("expired")):
            assert naukri_email.fetch({}) == []


class TestOldNaukriApiRemoved:
    def test_module_is_gone(self):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module("fetch.naukri")

    def test_not_wired_into_main(self):
        import fetch
        assert not hasattr(fetch, "fetch_naukri")
        src = open("main.py", encoding="utf-8").read()
        assert "jobapi" not in src
        assert '"naukri_email"' in src

    def test_no_code_calls_internal_search_api(self):
        import pathlib
        for path in pathlib.Path(".").rglob("*.py"):
            if "tests" in path.parts or "venv" in str(path):
                continue
            assert "naukri.com/jobapi" not in path.read_text(encoding="utf-8"), path
