"""
tests/test_visa_and_live_filter.py — Unit tests for Visa/Relocation tagging and Live URL checks.
"""

from unittest.mock import MagicMock, patch
from filter import tag_visa_sponsorship, is_url_live, apply_filters


class TestVisaSponsorshipTagging:
    def test_visa_sponsorship_keyword_matched(self):
        job = {
            "title": "Senior Data Analyst",
            "location": "Berlin, Germany",
            "description": "We offer visa sponsorship and relocation assistance for EU Blue Card eligible candidates.",
        }
        keywords = ["visa sponsorship", "relocation assistance", "eu blue card"]
        is_visa, term = tag_visa_sponsorship(job, keywords)
        assert is_visa is True
        assert term in keywords

    def test_visa_sponsorship_title_matched(self):
        job = {
            "title": "Business Analyst (Visa Sponsorship Provided)",
            "location": "Dubai, UAE",
            "description": "Join our team in Dubai.",
        }
        keywords = ["visa sponsorship"]
        is_visa, term = tag_visa_sponsorship(job, keywords)
        assert is_visa is True
        assert term == "visa sponsorship"

    def test_visa_sponsorship_no_match(self):
        job = {
            "title": "Product Analyst",
            "location": "Gurgaon, India",
            "description": "Standard local hiring process.",
        }
        keywords = ["visa sponsorship", "relocation provided"]
        is_visa, term = tag_visa_sponsorship(job, keywords)
        assert is_visa is False
        assert term is None


class TestLiveUrlAvailabilityCheck:
    @patch("requests.head")
    def test_live_url_check_404(self, mock_head):
        mock_resp = MagicMock()
        mock_resp.status_code = 404
        mock_head.return_value = mock_resp

        url = "https://example.com/job/expired-123"
        assert is_url_live(url) is False

    @patch("requests.head")
    def test_live_url_check_500_and_403(self, mock_head):
        for status in (400, 403, 500, 502, 503):
            mock_resp = MagicMock()
            mock_resp.status_code = status
            mock_head.return_value = mock_resp
            assert is_url_live("https://example.com/job/error-999") is False

    @patch("requests.get")
    @patch("requests.head")
    def test_live_url_check_redirect_to_generic_landing(self, mock_head, mock_get):
        # HEAD redirects from specific job posting to generic /careers page
        mock_head_resp = MagicMock()
        mock_head_resp.status_code = 200
        mock_head_resp.url = "https://example.com/careers"
        mock_head.return_value = mock_head_resp

        url = "https://example.com/job/specific-role-1234"
        assert is_url_live(url) is False

    @patch("requests.get")
    @patch("requests.head")
    def test_live_url_check_redirect_to_jobs_or_root(self, mock_head, mock_get):
        for landing_path in ("/jobs", "/search", "/search-results", "/en-us/careers", "/"):
            mock_head_resp = MagicMock()
            mock_head_resp.status_code = 200
            mock_head_resp.url = f"https://example.com{landing_path}"
            mock_head.return_value = mock_head_resp

            url = "https://example.com/job/data-analyst-5678"
            assert is_url_live(url) is False

    @patch("requests.get")
    @patch("requests.head")
    def test_live_url_check_closed_text(self, mock_head, mock_get):
        mock_head_resp = MagicMock()
        mock_head_resp.status_code = 200
        mock_head_resp.url = "https://example.com/job/closed-456"
        mock_head_resp.headers = {"content-type": "text/html"}
        mock_head.return_value = mock_head_resp

        mock_get_resp = MagicMock()
        mock_get_resp.status_code = 200
        mock_get_resp.url = "https://example.com/job/closed-456"
        mock_get_resp.headers = {"content-type": "text/html"}
        mock_get_resp.text = "<html><body>This position has been closed</body></html>"
        mock_get.return_value = mock_get_resp

        url = "https://example.com/job/closed-456"
        assert is_url_live(url) is False

    @patch("requests.get")
    @patch("requests.head")
    def test_live_url_check_expanded_closed_indicators(self, mock_head, mock_get):
        indicators = [
            "page not found",
            "404 - ",
            "404 not found",
            "job is inactive",
            "this vacancy is closed",
            "not currently accepting applications",
            "no longer accepting applications",
            "position filled",
        ]
        mock_head_resp = MagicMock()
        mock_head_resp.status_code = 200
        mock_head_resp.url = "https://example.com/job/test"
        mock_head_resp.headers = {"content-type": "text/html"}
        mock_head.return_value = mock_head_resp

        for ind in indicators:
            mock_get_resp = MagicMock()
            mock_get_resp.status_code = 200
            mock_get_resp.url = "https://example.com/job/test"
            mock_get_resp.headers = {"content-type": "text/html"}
            mock_get_resp.text = f"<html><body>Notice: {ind}. Please browse other jobs.</body></html>"
            mock_get.return_value = mock_get_resp

            assert is_url_live("https://example.com/job/test") is False

    @patch("requests.get")
    @patch("requests.head")
    def test_live_url_check_active(self, mock_head, mock_get):
        mock_head_resp = MagicMock()
        mock_head_resp.status_code = 200
        mock_head_resp.url = "https://example.com/job/active-789"
        mock_head_resp.headers = {"content-type": "text/html"}
        mock_head.return_value = mock_head_resp

        mock_get_resp = MagicMock()
        mock_get_resp.status_code = 200
        mock_get_resp.url = "https://example.com/job/active-789"
        mock_get_resp.headers = {"content-type": "text/html"}
        mock_get_resp.text = "<html><body>Active job listing details and apply button...</body></html>"
        mock_get.return_value = mock_get_resp

        url = "https://example.com/job/active-789"
        assert is_url_live(url) is True
