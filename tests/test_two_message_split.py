"""
tests/test_two_message_split.py — Unit tests for two-message Telegram digest split and formatting.
"""

import sys
import os
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest
from notify import _is_company_job, _format_job_html, _build_messages_for_group, send_telegram


class TestSourceClassification:
    def test_is_company_job_matches(self):
        assert _is_company_job({"source": "Wells Fargo Careers"}) is True
        assert _is_company_job({"source": "Mastercard Careers"}) is True
        assert _is_company_job({"source": "American Express Careers"}) is True
        assert _is_company_job({"source": "Company Careers"}) is True
        assert _is_company_job({"source": "Custom", "is_company_career": True}) is True

    def test_is_company_job_rejects_platforms(self):
        assert _is_company_job({"source": "RemoteOK"}) is False
        assert _is_company_job({"source": "WeWorkRemotely"}) is False
        assert _is_company_job({"source": "Indeed"}) is False
        assert _is_company_job({"source": "IIMJobs"}) is False
        assert _is_company_job({"source": "Naukri"}) is False
        assert _is_company_job({"source": "LinkedIn Job Alerts"}) is False


class TestHighlightFormatting:
    def test_highlight_badge_present(self):
        job = {
            "title": "Business Analyst",
            "company": "Wells Fargo",
            "location": "Bangalore",
            "url": "https://example.com/job",
            "highlighted": True,
            "visa_flagged": False,
            "comp_flagged": False,
        }
        html = _format_job_html(job)
        assert "• ⭐ <b><a href=" in html

    def test_highlight_and_visa_and_comp_badges(self):
        job = {
            "title": "Product Analyst",
            "company": "Mastercard",
            "location": "Gurgaon",
            "url": "https://example.com/job",
            "highlighted": True,
            "visa_flagged": True,
            "comp_flagged": True,
            "comp_if_available": "₹25 LPA",
        }
        html = _format_job_html(job)
        assert "⭐" in html
        assert "✈️ <b>[Visa/Relocation]</b>" in html
        assert "💰✅" in html


class TestTwoMessageDigestDelivery:
    @patch("notify._send_telegram")
    @patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "mock-token", "TELEGRAM_CHAT_ID": "12345"})
    def test_split_into_two_distinct_sends(self, mock_send):
        mock_send.return_value = True

        jobs = [
            # Company career listing
            {
                "title": "Business Analyst",
                "company": "Wells Fargo",
                "location": "Bangalore",
                "url": "https://example.com/c1",
                "source": "Wells Fargo Careers",
                "highlighted": True,
            },
            # Job platform listing
            {
                "title": "Data Analyst",
                "company": "Startup X",
                "location": "Remote",
                "url": "https://example.com/p1",
                "source": "RemoteOK",
                "highlighted": False,
            },
        ]

        config = {
            "notification": {
                "telegram": {
                    "max_jobs_per_message": 10,
                }
            }
        }

        success = send_telegram(jobs, config)
        assert success is True

        # Must call _send_telegram twice: once for company, once for platform
        assert mock_send.call_count == 2

        first_call_msgs = mock_send.call_args_list[0][0][2]
        second_call_msgs = mock_send.call_args_list[1][0][2]

        # First message should be Company Career Pages
        assert "🏢 <b>Company Career Pages Digest</b>" in first_call_msgs[0]
        assert "Wells Fargo" in first_call_msgs[0]

        # Second message should be Job Platforms
        assert "🌐 <b>Job Platforms Digest</b>" in second_call_msgs[0]
        assert "RemoteOK" in second_call_msgs[0]

    @patch("notify._send_telegram")
    @patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "mock-token", "TELEGRAM_CHAT_ID": "12345"})
    def test_single_category_only_sends_one_message(self, mock_send):
        mock_send.return_value = True

        company_only_jobs = [
            {
                "title": "Business Analyst",
                "company": "Mastercard",
                "location": "Pune",
                "url": "https://example.com/c2",
                "source": "Mastercard Careers",
                "highlighted": True,
            }
        ]

        config = {"notification": {"telegram": {"max_jobs_per_message": 10}}}
        success = send_telegram(company_only_jobs, config)
        assert success is True
        assert mock_send.call_count == 1
        msgs = mock_send.call_args_list[0][0][2]
        assert "🏢 <b>Company Career Pages Digest</b>" in msgs[0]
