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


# --- Formats seen in real Naukri mail (Dec 2026); synthetic copies of the layout ---

def _dl(target: str) -> str:
    """A dl.naukri.com tracking link whose redirect= holds the real target."""
    return "https://dl.naukri.com?data=%7B%22clickPosition%22%3A1%7D&redirect=" + quote(target, safe="")


SIMILAR_JOBS_HTML = f"""
<html><body>
<p>Similar jobs for you</p>
<table><tr><td>
  <a href="{_dl('https://www.naukri.com/job-listings-genai-consultant-zeta-gurugram-2-to-5-years-121126913652?xp=1&utm_source=suggestedJD')}">
    <div>GenAI Consultant</div><div>Zeta Labs</div><div>4.3</div><div>Gurugram</div></a>
</td></tr></table>
</body></html>
"""

INVITE_HTML = """
<html><body>
<p style="display:none">Job invite from recruiter. Apply now!</p>
<div>Pranjal, you're invited to apply to this job</div>
<div>Hiring for Acme Cloud</div><div>Posted by Talent Partners</div>
<div>AI Solutions Analyst</div><div>Bengaluru, Delhi / NCR</div>
<div>2 - 5 years</div><div>Not Disclosed</div><div>In office</div>
<a href="https://www.naukri.com/durl/abc">Apply now</a>
<div>Job description</div><div>Build GenAI pilots for cloud cost optimisation.</div>
</body></html>
"""

DIGEST_HTML = """
<html><body>
<div>Apply to these new jobs directly sent by recruiters</div>
<a href="https://www.naukri.com/mnjuser/inbox?utmMedium=email&src=rmj_digest&mailId=200726808063&type=digestNvite">
  <table><tr><td>FinOps Analyst</td></tr>
  <tr><td><a href="https://www.naukri.com/mnjuser/inbox?src=rmj_digest&mailId=200726808063&type=digestNvite">Gurugram</a></td></tr>
  <tr><td><span>3 - 5 Years</span> <span>₹</span> <span>12.0 - 20.0 LPA</span></td></tr>
  <tr><td>Rashi</td></tr></table>
</a>
<a href="https://www.naukri.com/mnjuser/inbox?src=rmj_digest_view_all">View all jobs</a>
</body></html>
"""


class TestRealNaukriFormats:
    def test_redirect_parameter_link_without_slug(self):
        href = _dl("https://www.naukri.com/job-listings-291126804155?xp=1&utm_source=appliedJD")
        assert _canonical_job(href) == ("291126804155", "", "https://www.naukri.com/job-listings-291126804155")

    def test_similar_jobs_via_dl_links(self):
        jobs = _parse_naukri_email(make_raw_email("Jobs you may like", html=SIMILAR_JOBS_HTML), message_id="s1")
        assert len(jobs) == 1
        assert jobs[0]["title"] == "GenAI Consultant"
        assert jobs[0]["company"] == "Zeta Labs"
        assert jobs[0]["location"] == "Gurugram"
        assert jobs[0]["url"].endswith("-121126913652")

    def test_recruiter_job_invite(self):
        raw = make_raw_email("✉️ Job | AI Solutions Analyst in Acme Cloud - Bengaluru, Delhi / NCR",
                             html=INVITE_HTML, sender="Talent Partners <x1@naukri.com>")
        jobs = _parse_naukri_email(raw, message_id="inv1")
        assert len(jobs) == 1
        job = jobs[0]
        assert job["title"] == "AI Solutions Analyst"
        assert job["company"] == "Acme Cloud"
        assert job["location"] == "Bengaluru, Delhi / NCR"
        assert job["url"] == "https://mail.google.com/mail/u/0/#all/inv1"
        assert "2 - 5 years" in job["description"]
        assert "GenAI pilots" in job["description"]

    def test_recruiter_digest(self):
        raw = make_raw_email("You have a new job in your inbox!", html=DIGEST_HTML)
        jobs = _parse_naukri_email(raw, message_id="d1")
        assert len(jobs) == 1
        job = jobs[0]
        assert job["title"] == "FinOps Analyst"
        assert job["location"] == "Gurugram"
        assert job["url"] == "https://www.naukri.com/mnjuser/inbox?mailId=200726808063"
        assert job["comp_if_available"] == "12.0 - 20.0 LPA"
        assert "3 - 5 Years" in job["description"]

    @pytest.mark.parametrize("subject", [
        "Be first to apply—with Neo🚀",
        "2 recruiter(s) expressed interest in your Naukri profile",
        "Recruiters may never reach your profile",
        "IIT Mandi iHub × Naukri 360: AI Bootcamp",
        "Know your service progress so far on Naukri.com",
    ])
    def test_marketing_mail_yields_no_jobs(self, subject):
        raw = make_raw_email(subject, html="<p>Neo scans thousands of jobs for you. Upgrade now.</p>")
        assert _parse_naukri_email(raw, message_id="m1") == []

    def test_query_skips_minis_newsletters(self):
        assert "-from:minis.naukri.com" in NAUKRI_QUERY
