"""
tests/test_applications.py — Application confirmation mails → Google Sheet
(Gmail and Sheets APIs mocked), plus the Sheets scope in setup_gmail.py and
the shared Gmail auth helper.
"""

import json
import os
from unittest.mock import MagicMock, patch

import pytest

import applications
from applications import (
    HEADER, build_query, extract_company_role, is_rejection, log_applications, parse_confirmation,
)
from tests.email_fixtures import make_raw_email, make_gmail_service

CONFIG = {"application_tracking": {"enabled": True, "sheet_tab": "Applications", "lookback_days": 8}}


class TestSubjectParsing:
    @pytest.mark.parametrize("subject,sender,company,role", [
        ("Your application was sent to HSBC", "LinkedIn <jobs-noreply@linkedin.com>", "HSBC", ""),
        ("Thank you for applying to the AI Consultant position at Deloitte", "", "Deloitte", "AI Consultant"),
        ("Thank you for applying to Mastercard", "", "Mastercard", ""),
        ("Thanks for applying for FinOps Analyst", "Acme Careers <careers@acme.com>", "Acme", "FinOps Analyst"),
        ("Application received: AI Business Analyst - Wells Fargo", "", "Wells Fargo", "AI Business Analyst"),
        ("You have successfully applied for GenAI Consultant at Fractal", "Naukri <info@naukri.com>",
         "Fractal", "GenAI Consultant"),
        ("We have received your application", "Talent Acquisition at Citi <no-reply@citi.com>", "Citi", ""),
        ("Re: Thank you for your application to Visa", "", "Visa", ""),
    ])
    def test_extract(self, subject, sender, company, role):
        assert extract_company_role(subject, sender) == (company, role)

    def test_company_from_sender_domain_when_name_is_noise(self):
        company, _ = extract_company_role("Application submitted", "noreply@careers.razorpay.com")
        assert company == "Razorpay"


class TestParseConfirmation:
    def test_linkedin_confirmation(self):
        raw = make_raw_email("Your application was sent to HSBC", text="Your application was sent.",
                             sender="LinkedIn <jobs-noreply@linkedin.com>")
        entry = parse_confirmation(raw, "m1")
        assert entry["company"] == "HSBC"
        assert entry["platform"] == "LinkedIn"
        assert entry["message_id"] == "m1"
        assert entry["email_date"].startswith("2026-12-14")

    def test_rejection_is_skipped(self):
        raw = make_raw_email("Thank you for your application to Visa",
                             text="Unfortunately, we have decided not to move forward.",
                             sender="Visa <careers@visa.com>")
        assert parse_confirmation(raw, "m2") is None
        assert is_rejection("we regret to inform you")

    def test_unrelated_subject_is_skipped(self):
        raw = make_raw_email("Your weekly newsletter", text="hello", sender="x@y.com")
        assert parse_confirmation(raw, "m3") is None

    def test_query_covers_phrases(self):
        q = build_query(8)
        assert q.startswith("newer_than:8d (")
        assert 'subject:"thank you for applying"' in q
        assert 'subject:"your application was sent"' in q


def _mails():
    return {
        "a1": make_raw_email("Your application was sent to HSBC", text="sent",
                             sender="LinkedIn <jobs-noreply@linkedin.com>",
                             date="Tue, 15 Dec 2026 10:00:00 +0530"),
        "a2": make_raw_email("Thank you for applying to the FinOps Analyst position at Citi", text="thanks",
                             sender="Citi Careers <careers@citi.myworkday.com>",
                             date="Mon, 14 Dec 2026 10:00:00 +0530"),
        "a3": make_raw_email("Thank you for your application to Visa", text="Unfortunately not selected",
                             sender="Visa <careers@visa.com>"),
    }


def _sheets(existing_tabs=("Applications",), header=True, logged_ids=()):
    sheets = MagicMock()
    ss = sheets.spreadsheets.return_value
    ss.get.return_value.execute.return_value = {"sheets": [{"properties": {"title": t}} for t in existing_tabs]}

    def _values_get(spreadsheetId, range):
        call = MagicMock()
        if range.endswith("A1:G1"):
            call.execute.return_value = {"values": [HEADER]} if header else {}
        else:
            call.execute.return_value = {"values": [[i] for i in logged_ids]}
        return call

    ss.values.return_value.get.side_effect = _values_get
    return sheets


class TestLogApplications:
    @patch.dict(os.environ, {"JOB_PIPELINE_SHEET_ID": "sheet123"})
    def test_appends_new_rows_oldest_first(self):
        sheets = _sheets()
        n = log_applications(CONFIG, gmail=make_gmail_service(_mails()), sheets=sheets)
        assert n == 2
        append = sheets.spreadsheets.return_value.values.return_value.append
        kwargs = append.call_args.kwargs
        assert kwargs["spreadsheetId"] == "sheet123"
        assert kwargs["range"] == "'Applications'!A1"
        rows = kwargs["body"]["values"]
        assert [r[2] for r in rows] == ["Citi", "HSBC"]   # sorted by email date
        assert rows[0][3] == "FinOps Analyst"
        assert rows[0][4] == "Workday"
        assert rows[0][6] == "a2"
        assert len(rows[0]) == len(HEADER)

    @patch.dict(os.environ, {"JOB_PIPELINE_SHEET_ID": "sheet123"})
    def test_skips_already_logged_message_ids(self):
        sheets = _sheets(logged_ids=("a1", "a2"))
        n = log_applications(CONFIG, gmail=make_gmail_service(_mails()), sheets=sheets)
        assert n == 0
        sheets.spreadsheets.return_value.values.return_value.append.assert_not_called()

    @patch.dict(os.environ, {"JOB_PIPELINE_SHEET_ID": "sheet123"})
    def test_creates_missing_tab_with_header(self):
        sheets = _sheets(existing_tabs=("Sheet1",), header=False)
        log_applications(CONFIG, gmail=make_gmail_service(_mails()), sheets=sheets)
        ss = sheets.spreadsheets.return_value
        body = ss.batchUpdate.call_args.kwargs["body"]
        assert body["requests"][0]["addSheet"]["properties"]["title"] == "Applications"
        update = ss.values.return_value.update.call_args.kwargs
        assert update["body"]["values"] == [HEADER]

    @patch.dict(os.environ, {"JOB_PIPELINE_SHEET_ID": "sheet123"})
    def test_dry_run_never_touches_sheet(self, capsys):
        with patch.object(applications, "get_sheets_service") as get_sheets:
            n = log_applications(CONFIG, dry_run=True, gmail=make_gmail_service(_mails()))
        assert n == 2
        get_sheets.assert_not_called()
        assert "DRY RUN" in capsys.readouterr().out

    def test_no_sheet_id_skips(self):
        env = {k: v for k, v in os.environ.items() if k != "JOB_PIPELINE_SHEET_ID"}
        with patch.dict(os.environ, env, clear=True), patch.object(applications, "get_gmail_service") as gm:
            assert log_applications(CONFIG) == 0
        gm.assert_not_called()

    def test_disabled_in_config(self):
        assert log_applications({"application_tracking": {"enabled": False}}) == 0

    @patch.dict(os.environ, {"JOB_PIPELINE_SHEET_ID": "sheet123"})
    def test_errors_never_raise(self):
        gmail = MagicMock()
        gmail.users.side_effect = RuntimeError("boom")
        assert log_applications(CONFIG, gmail=gmail, sheets=_sheets()) == 0

    @patch.dict(os.environ, {"JOB_PIPELINE_SHEET_ID": "sheet123"})
    def test_missing_sheets_scope_skips_writing(self):
        with patch.object(applications, "get_sheets_service", return_value=None):
            assert log_applications(CONFIG, gmail=make_gmail_service(_mails())) == 0


class TestSetupGmailScopes:
    def test_requests_gmail_and_sheets(self):
        import setup_gmail
        assert "https://www.googleapis.com/auth/gmail.readonly" in setup_gmail.SCOPES
        assert "https://www.googleapis.com/auth/spreadsheets" in setup_gmail.SCOPES

    def test_old_gmail_only_token_needs_reauth(self, tmp_path):
        import setup_gmail
        token = tmp_path / "token.json"
        token.write_text(json.dumps({"scopes": ["https://www.googleapis.com/auth/gmail.readonly"]}))
        assert setup_gmail.missing_scopes(str(token)) == ["https://www.googleapis.com/auth/spreadsheets"]
        token.write_text(json.dumps({"scopes": setup_gmail.SCOPES}))
        assert setup_gmail.missing_scopes(str(token)) == []


class TestGmailAuth:
    def test_token_scopes_and_sheets_guard(self, tmp_path):
        from fetch import gmail_auth
        token = tmp_path / "token.json"
        token.write_text(json.dumps({"scopes": [gmail_auth.GMAIL_READONLY_SCOPE]}))
        with patch.dict(os.environ, {"GMAIL_TOKEN_PATH": str(token)}), \
             patch.object(gmail_auth, "load_credentials", return_value=MagicMock()):
            assert gmail_auth.token_scopes() == [gmail_auth.GMAIL_READONLY_SCOPE]
            assert gmail_auth.get_sheets_service() is None

    def test_loads_with_scopes_from_token_file(self, tmp_path):
        """Refreshing for Gmail must not strip the Sheets scope from token.json."""
        from fetch import gmail_auth
        token = tmp_path / "token.json"
        scopes = [gmail_auth.GMAIL_READONLY_SCOPE, gmail_auth.SHEETS_SCOPE]
        token.write_text(json.dumps({
            "token": "t", "refresh_token": "r", "client_id": "c", "client_secret": "s",
            "token_uri": "https://oauth2.googleapis.com/token", "scopes": scopes,
        }))
        with patch.dict(os.environ, {"GMAIL_TOKEN_PATH": str(token)}), \
             patch.object(gmail_auth, "_cached_creds", None), \
             patch("google.oauth2.credentials.Credentials.from_authorized_user_file") as load:
            load.return_value = MagicMock(expired=False, valid=True)
            gmail_auth.load_credentials()
        assert load.call_args.kwargs["scopes"] == scopes

    def test_missing_token_returns_none(self, tmp_path):
        from fetch import gmail_auth
        with patch.dict(os.environ, {"GMAIL_TOKEN_PATH": str(tmp_path / "nope.json")}), \
             patch.object(gmail_auth, "_cached_creds", None):
            assert gmail_auth.load_credentials() is None


# --- Naukri batch confirmations: "You applied for N jobs on DD Mon" ---

NAUKRI_APPLIED_HTML = """
<html><body>
<div>Your applications were sent, Good luck!</div>
<div>Applied on December 14, 2026</div>
<a href="https://dl.naukri.com?data=x&redirect=https%3A%2F%2Fwww.naukri.com%2Fjob-listings-111126804155%3Fxp%3D1%26utm_source%3DappliedJD">
  <div>AI Consultant</div><div>Zeta Labs</div></a>
<a href="https://dl.naukri.com?data=x&redirect=https%3A%2F%2Fwww.naukri.com%2Fjob-listings-222126804155%3Fxp%3D2%26utm_source%3DappliedJD">
  <div>FinOps Analyst</div><div>CloudCo</div></a>
<a href="https://www.naukri.com/myapply/historypage">Track applications</a>
<div>Similar jobs for you</div>
<a href="https://dl.naukri.com?data=x&redirect=https%3A%2F%2Fwww.naukri.com%2Fjob-listings-x-333126804155%3Futm_source%3DsuggestedJD">
  <div>Data Analyst</div><div>Other Co</div></a>
</body></html>
"""


class TestNaukriApplied:
    def _raw(self, html=NAUKRI_APPLIED_HTML):
        return make_raw_email("You applied for 2 jobs on 14 Dec", html=html, sender="Naukri <info@naukri.com>")

    def test_one_row_per_applied_job_and_similar_jobs_ignored(self):
        entries = applications.parse_confirmations(self._raw(), "n1")
        assert [(e["role"], e["company"]) for e in entries] == [
            ("AI Consultant", "Zeta Labs"), ("FinOps Analyst", "CloudCo")]
        assert [e["message_id"] for e in entries] == ["n1#1", "n1#2"]
        assert all(e["platform"] == "Naukri" for e in entries)

    def test_text_fallback_without_applied_links(self):
        html = ("<div>Applied on December 14, 2026</div><div>AI Business Analyst</div><div>Acme</div>"
                "<a href='https://www.naukri.com/myapply'>Track applications</a>"
                "<div>Similar jobs for you</div><div>Other</div>")
        entries = applications.parse_confirmations(self._raw(html), "n2")
        assert [(e["role"], e["company"]) for e in entries] == [("AI Business Analyst", "Acme")]

    def test_not_naukri_sender_is_not_a_batch(self):
        raw = make_raw_email("You applied for 2 jobs on 14 Dec", html=NAUKRI_APPLIED_HTML, sender="x@spam.com")
        assert applications.parse_confirmations(raw, "n3") == []

    def test_query_includes_naukri(self):
        assert '(from:naukri.com subject:"you applied for")' in build_query(8)

    def test_collect_expands_batch(self):
        gmail = make_gmail_service({"n1": self._raw()})
        entries = applications.collect_confirmations(CONFIG, gmail=gmail)
        assert len(entries) == 2
