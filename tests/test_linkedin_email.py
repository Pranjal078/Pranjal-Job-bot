"""
tests/test_linkedin_email.py — LinkedIn job-alert parsing, on a synthetic copy
of the 2026 alert layout (logo link first, then the titled link, then a
"Company · Location" line).
"""

from fetch.linkedin_email import _parse_linkedin_email
from tests.email_fixtures import make_raw_email


def _card(job_id: str, title: str, line: str) -> str:
    href = f"https://www.linkedin.com/comm/jobs/view/{job_id}/?trackingId=abc%3D%3D&refId=x"
    return f"""
    <table><tbody>
      <tr><td><a href="{href}"><img alt=""></a></td></tr>
      <tr><td><table><tbody>
        <tr><td><a href="{href}">{title}</a></td></tr>
        <tr><td><p>{line}</p></td></tr>
        <tr><td><span>Easy Apply</span></td></tr>
      </tbody></table></td></tr>
    </tbody></table>"""


ALERT_2026 = f"""<html><body>
<a href="https://www.linkedin.com/comm/jobs/search-results/?keywords=analyst">Hi Pranjal, see jobs</a>
{_card("4484223632", "FinOps Analyst – Infrastructure &amp; Technology", "Intelex Technologies ULC · India (Remote)")}
{_card("4499370274", "Business Analyst", "Data Eminence · Bengaluru (On-site)")}
<a href="https://www.linkedin.com/comm/jobs/alerts">Manage alerts</a>
</body></html>"""


def test_logo_link_first_does_not_drop_the_job():
    raw = make_raw_email("Intelex is hiring", html=ALERT_2026,
                         sender="LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>")
    jobs = _parse_linkedin_email(raw)
    assert [j["title"] for j in jobs] == ["FinOps Analyst – Infrastructure & Technology", "Business Analyst"]
    assert [j["url"] for j in jobs] == ["https://www.linkedin.com/jobs/view/4484223632",
                                        "https://www.linkedin.com/jobs/view/4499370274"]


def test_company_and_location_from_dot_line():
    jobs = _parse_linkedin_email(make_raw_email("x", html=ALERT_2026))
    assert (jobs[0]["company"], jobs[0]["location"]) == ("Intelex Technologies ULC", "India (Remote)")
    assert (jobs[1]["company"], jobs[1]["location"]) == ("Data Eminence", "Bengaluru (On-site)")
