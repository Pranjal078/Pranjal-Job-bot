"""
tests/test_hsbc_eightfold.py — HSBC via the Eightfold careers API (mocked HTTP).
"""

from unittest.mock import MagicMock, patch

import yaml

from fetch.company_careers import _fetch_eightfold, _fetch_hsbc, _FETCHERS, fetch, HSBC_EIGHTFOLD_BASE


def _resp(payload):
    r = MagicMock()
    r.status_code = 200
    r.json.return_value = payload
    r.raise_for_status.return_value = None
    return r


CLASSIC = {
    "positions": [
        {
            "id": 563019123,
            "name": "AI Business Analyst",
            "location": "Gurugram, Haryana, India",
            "locations": ["Gurugram, Haryana, India"],
            "t_create": 1765843200,  # 2025-12-16
            "canonicalPositionUrl": "https://portal.careers.hsbc.com/careers/job/563019123",
            "job_description": "<p>2-5 years of experience in <b>GenAI</b> delivery.</p>",
        },
        {
            "id": 563019124,
            "name": "FinOps Analyst",
            "location": "",
            "locations": ["Bangalore, Karnataka, India", "Hyderabad, India"],
            "t_create": 1765843200,
            "work_location_option": "remote",
        },
    ],
    "count": 2,
}

WRAPPED = {
    "data": {
        "positions": [
            {
                "id": 77,
                "name": "Cloud Cost Consultant",
                "locations": ["Bengaluru, India"],
                "postedTs": 1765843200,
                "positionUrl": "/careers/job/77",
            }
        ]
    }
}


class TestEightfoldFetcher:
    @patch("fetch.company_careers.requests.get")
    def test_classic_response(self, mock_get):
        mock_get.return_value = _resp(CLASSIC)
        jobs = _fetch_eightfold("HSBC", "https://portal.careers.hsbc.com", "hsbc.com", ["analyst"])
        assert [j["title"] for j in jobs] == ["AI Business Analyst", "FinOps Analyst"]

        first = jobs[0]
        assert first["company"] == "HSBC"
        assert first["source"] == "HSBC Careers"
        assert first["url"] == "https://portal.careers.hsbc.com/careers/job/563019123"
        assert first["location"] == "Gurugram, Haryana, India"
        assert first["posted_date"].startswith("2025-12-16")
        assert "<p>" not in first["description"] and "GenAI" in first["description"]

        second = jobs[1]
        assert "Bangalore" in second["location"] and "(Remote)" in second["location"]
        assert second["url"] == "https://portal.careers.hsbc.com/careers/job/563019124"

        url = mock_get.call_args.args[0]
        params = mock_get.call_args.kwargs["params"]
        assert url == "https://portal.careers.hsbc.com/api/apply/v2/jobs"
        assert params["domain"] == "hsbc.com"
        assert params["query"] == "analyst"
        assert params["location"] == "India"

    @patch("fetch.company_careers.requests.get")
    def test_wrapped_response_and_relative_url(self, mock_get):
        mock_get.return_value = _resp(WRAPPED)
        jobs = _fetch_eightfold("HSBC", "https://portal.careers.hsbc.com/", "hsbc.com", ["consultant"])
        assert len(jobs) == 1
        assert jobs[0]["url"] == "https://portal.careers.hsbc.com/careers/job/77"
        assert jobs[0]["location"] == "Bengaluru, India"
        assert jobs[0]["posted_date"].startswith("2025-12-16")

    @patch("fetch.company_careers.requests.get")
    def test_dedupes_across_queries(self, mock_get):
        mock_get.return_value = _resp(CLASSIC)
        jobs = _fetch_eightfold("HSBC", "https://x", "hsbc.com", ["analyst", "consultant", "finops"])
        assert len(jobs) == 2
        assert mock_get.call_count == 3

    @patch("fetch.company_careers.requests.get")
    def test_one_failing_query_does_not_stop_others(self, mock_get):
        mock_get.side_effect = [Exception("timeout"), _resp(WRAPPED)]
        jobs = _fetch_eightfold("HSBC", "https://x", "hsbc.com", ["analyst", "consultant"])
        assert len(jobs) == 1

    @patch("fetch.company_careers.requests.get")
    def test_hsbc_uses_hsbc_tenant(self, mock_get):
        mock_get.return_value = _resp({"positions": []})
        assert _fetch_hsbc() == []
        assert mock_get.call_args.args[0] == f"{HSBC_EIGHTFOLD_BASE}/api/apply/v2/jobs"
        assert mock_get.call_args.kwargs["params"]["domain"] == "hsbc.com"


class TestHsbcWiring:
    def test_dispatcher_has_hsbc(self):
        assert _FETCHERS["hsbc"] is _fetch_hsbc

    def test_enabled_in_config(self):
        config = yaml.safe_load(open("config.yaml", encoding="utf-8"))
        hsbc = [c for c in config["company_targets"] if c["type"] == "hsbc"]
        assert hsbc and hsbc[0]["enabled"] is True

    @patch("fetch.company_careers.requests.get")
    def test_fetch_dispatches_hsbc(self, mock_get):
        mock_get.return_value = _resp(CLASSIC)
        jobs = fetch({"company_targets": [{"name": "HSBC", "type": "hsbc", "enabled": True}]})
        assert {j["company"] for j in jobs} == {"HSBC"}
