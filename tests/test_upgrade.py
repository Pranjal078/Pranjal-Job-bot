"""
tests/test_upgrade.py — Experience rule, board-email parsers (iimjobs / Indeed / foundit),
location weights and final ranking. Email fixtures copy the real mail structure
(Dec 2026) with placeholder links and no personal data.
"""

import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
import yaml

from experience import band_label, classify, job_band, parse_band, settings
from fetch.board_emails import parse_foundit, parse_iimjobs, parse_indeed
from locations import cities_in, location_weight, recompute_weights, SEED_WEIGHTS
from rank import rank_jobs


@pytest.fixture(scope="module")
def config():
    with open("config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


# ── Experience rule ───────────────────────────────────────────────────────

CFG = settings({"experience": {"core_range": [1, 4], "stretch": {"enabled": True, "max_floor": 3}}})


@pytest.mark.parametrize("text,bucket", [
    ("1-3 Yrs", "core"), ("2-4 years", "core"), ("3-4 yrs", "core"), ("1-2 Yrs", "core"),
    ("4 years of experience", "core"), ("2 years of relevant experience", "core"),
    ("3+ years", "core"), ("minimum 2 years", "core"),
    ("2-5 Yrs", "stretch"), ("3-6 years", "stretch"), ("1-5 Yrs", "stretch"),
    ("0-2 years", "drop"), ("0-3 Yrs", "drop"), ("4-7 years", "drop"), ("5+ years", "drop"),
    ("6-10 yrs", "drop"), ("4+ years", "drop"),
    ("no years here", "unknown"),
])
def test_classify(text, bucket):
    assert classify(parse_band(text), CFG) == bucket


def test_stretch_off_drops_overlaps():
    cfg = dict(CFG, stretch_enabled=False)
    assert classify(parse_band("2-5 yrs"), cfg) == "drop"


def test_structured_field_beats_description():
    job = {"title": "Business Analyst", "experience": "2-4 Yrs", "description": "8+ years preferred for lead"}
    assert job_band(job) == (2, 4)
    assert band_label((2, 4)) == "2-4 yrs" and band_label((3, None)) == "3+ yrs" and band_label(None) == "exp?"


# ── iimjobs ───────────────────────────────────────────────────────────────

def _iim_link(slug_id: str) -> str:
    return ("https://cm.iimjobs.com?data=%7B%7D&redirect=https%3A%2F%2Fwww.iimjobs.com%2Fj%2F"
            f"{slug_id}%3Fref%3Dep%26utm_source%3Demail")


IIM_HTML = f"""<html><body>
<p>Hi there,</p><p>Jobs recommended for you</p>
<a href="{_iim_link('acme-quant-analytics-analyst-1753088')}"><div>Quant Analytics Analyst</div><span>☆</span>
  <div>Acme Bank&nbsp;&nbsp;·&nbsp;&nbsp;2-5 Yrs&nbsp;&nbsp;·&nbsp;&nbsp;Bangalore</div></a>
<p>Description:Join the card marketing analytics team.</p>
<a href="{_iim_link('acme-quant-analytics-analyst-1753088')}">View more</a>
<a href="https://www.iimjobs.com/one-click-apply?jobId=1753088&jsAuth=SECRET">Apply Now</a>
<a href="{_iim_link('beta-business-analyst-1753650')}"><div>Business Analyst</div>
  <div>Beta Apps · 2-4 Yrs · Bangalore</div></a>
<a href="{_iim_link('gamma-product-analyst-1752343')}"><div>Product Analyst</div>
  <div>Gamma Cards · 1-2 Yrs · Anywhere in India/Multiple Locations</div></a>
<a href="https://www.iimjobs.com/jobfeed/?ref=ep">See All Matching Jobs →</a>
</body></html>"""


def test_parse_iimjobs():
    jobs = parse_iimjobs(IIM_HTML, "2026-12-19T09:00:00+00:00", "m1")
    assert [(j["title"], j["company"], j["experience"], j["location"]) for j in jobs] == [
        ("Quant Analytics Analyst", "Acme Bank", "2-5 Yrs", "Bangalore"),
        ("Business Analyst", "Beta Apps", "2-4 Yrs", "Bangalore"),
        ("Product Analyst", "Gamma Cards", "1-2 Yrs", "Anywhere in India/Multiple Locations"),
    ]
    assert jobs[0]["url"] == "https://www.iimjobs.com/j/acme-quant-analytics-analyst-1753088"
    assert jobs[0]["description"].startswith("Join the card")
    assert all("jsAuth" not in j["url"] for j in jobs)


# ── Indeed ────────────────────────────────────────────────────────────────

INDEED_MATCH = """<html><body><p>Hi there, Myco is seeking a Data Analyst.</p>
<a href="https://cts.indeed.com/v3/VIEW">View job</a>
<a href="https://cts.indeed.com/v3/BAD">This is a bad match</a>
<p>Data Analyst</p><p>Myco</p><p>Bengaluru, Karnataka</p><p>Job type</p><p>Full-time</p>
<p>Job description preview</p><p>Analyse customer data with SQL and Python.</p></body></html>"""

INDEED_ALERT = """<html><body>
<a href="https://in.indeed.com/rc/clk?jk=111">Business Analyst</a><p>Alpha Ltd</p><p>Pune, Maharashtra</p>
<a href="https://in.indeed.com/rc/clk?jk=222">AI Consultant</a><p>Beta Ltd</p><p>Gurugram, Haryana</p>
<a href="https://cts.indeed.com/unsub">Unsubscribe</a></body></html>"""


def test_parse_indeed_match_mail():
    jobs = parse_indeed(INDEED_MATCH, "Data Analyst @ Myco", "2026-12-19", "m2")
    assert len(jobs) == 1
    j = jobs[0]
    assert (j["title"], j["company"], j["location"]) == ("Data Analyst", "Myco", "Bengaluru, Karnataka")
    assert j["url"] == "https://cts.indeed.com/v3/VIEW"
    assert "SQL" in j["description"]


def test_parse_indeed_alert_mail():
    jobs = parse_indeed(INDEED_ALERT, "2 new jobs for business analyst", "2026-12-19", "m3")
    assert [(j["title"], j["company"], j["location"]) for j in jobs] == [
        ("Business Analyst", "Alpha Ltd", "Pune, Maharashtra"),
        ("AI Consultant", "Beta Ltd", "Gurugram, Haryana"),
    ]


# ── foundit ───────────────────────────────────────────────────────────────

FOUNDIT_INVITE = """<html><body><p>This role is a great match!</p>
<p>We came across your profile and believe it's a strong match for our</p><p>Business Finance Consultant</p>
<p>at</p><p>Delta Consulting Pvt Ltd</p><p>.</p>
<p>Job Title:</p><p>Business Finance Consultant</p>
<p>Skills Required:</p><p>FP&amp;A, MIS, SAP</p>
<p>Experience:</p><p>5-8 Years</p>
<p>Location:</p><p>Bengaluru / Bangalore, Delhi</p>
<a href="https://www.foundit.in/rio/autoLogin/seeker/TOKEN">Apply Now</a></body></html>"""


def test_parse_foundit_invite_uses_gmail_link_not_login_link():
    jobs = parse_foundit(FOUNDIT_INVITE,
                         "You're invited to apply for the Business Finance Consultant role at Delta Consulting Pvt Ltd",
                         "2026-12-17", "m4")
    j = jobs[0]
    assert (j["title"], j["company"], j["experience"]) == ("Business Finance Consultant", "Delta Consulting Pvt Ltd", "5-8 Years")
    assert j["location"] == "Bengaluru / Bangalore, Delhi"
    assert j["url"].startswith("https://mail.google.com/") and "TOKEN" not in j["url"]
    assert j["recruiter_invite"] is True


def test_foundit_non_job_mail_yields_nothing():
    assert parse_foundit("<p>Your profile ranking is taking a hit</p>", "Your profile ranking", "d", "m5") == []


# ── Locations ─────────────────────────────────────────────────────────────

def test_cities_and_best_weight():
    assert cities_in("Bangalore/Delhi NCR") == ["Bengaluru", "Delhi NCR"]
    assert location_weight("Gurgaon/Gurugram", SEED_WEIGHTS) == (0.39, "Delhi NCR")
    assert location_weight("Pune, Bengaluru", SEED_WEIGHTS) == (1.0, "Bengaluru")
    assert location_weight("Kolkata", SEED_WEIGHTS) == (0.0, None)


def test_recompute_weights_from_history(tmp_path):
    db = tmp_path / "jobs.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE seen_jobs (url_hash TEXT, location TEXT, seen_at TEXT)")
    now = datetime.now(timezone.utc).isoformat()
    rows = [("Pune",)] * 40 + [("Bengaluru",)] * 20 + [("Hyderabad",)] * 10
    con.executemany("INSERT INTO seen_jobs (location, seen_at) VALUES (?, ?)", [(r[0], now) for r in rows])
    con.commit(); con.close()
    w = recompute_weights(str(db), {}, min_jobs=30)
    assert w["Bengaluru"] == 1.0          # pinned
    assert w["Pune"] == 1.0 and w["Hyderabad"] == 0.25
    assert w["Chennai"] == 0.05           # no history → floor


def test_recompute_keeps_seeds_with_little_history(tmp_path):
    db = tmp_path / "jobs.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE seen_jobs (url_hash TEXT, location TEXT, seen_at TEXT)")
    con.commit(); con.close()
    assert recompute_weights(str(db), {}) == SEED_WEIGHTS


# ── Ranking ───────────────────────────────────────────────────────────────

def _ranked(**kw):
    base = {"title": "Business Analyst", "company": "Unknown Co", "source": "iimjobs (Email)",
            "posted_date": datetime.now(timezone.utc).isoformat(), "relevance_score": 70,
            "location_weight": 1.0, "city": "Bengaluru", "exp_bucket": "core"}
    base.update(kw)
    return base


def test_rank_orders_and_buckets(config):
    jobs = [
        _ranked(title="Low fit", ai_score=30, coverage=20, location_weight=0.16),
        _ranked(title="Target in BLR", company="HSBC", ai_score=85, coverage=80),
        _ranked(title="Good in Pune", ai_score=80, coverage=75, location_weight=0.29, city="Pune"),
    ]
    sent = rank_jobs(jobs, config)
    assert [j["title"] for j in sent][0] == "Target in BLR"
    assert sent[0]["bucket"] == "apply_today" and sent[0]["target_company"]
    assert "Low fit" not in [j["title"] for j in sent]


def test_bengaluru_beats_same_job_elsewhere(config):
    a = _ranked(title="BLR", ai_score=70, coverage=70)
    b = _ranked(title="CHE", ai_score=70, coverage=70, location_weight=0.16, city="Chennai")
    rank_jobs([a, b], config)
    assert a["final_score"] > b["final_score"]


def test_stretch_section_is_capped(config):
    jobs = [_ranked(title=f"S{i}", exp_bucket="stretch", ai_score=90, coverage=90) for i in range(8)]
    sent = rank_jobs(jobs, config)
    assert sum(1 for j in sent if j["bucket"] == "stretch") == config["experience"]["stretch"]["daily_cap"]


def test_unknown_experience_penalised(config):
    known = _ranked(title="K", ai_score=70, coverage=70)
    unknown = _ranked(title="U", ai_score=70, coverage=70, exp_bucket="unknown")
    rank_jobs([known, unknown], config)
    assert known["final_score"] - unknown["final_score"] == pytest.approx(10, abs=0.11)


def test_recruiter_invite_gets_target_and_apply_path_boost(config):
    plain = _ranked(title="P", ai_score=70, coverage=70)
    invite = _ranked(title="I", ai_score=70, coverage=70, recruiter_invite=True)
    rank_jobs([plain, invite], config)
    assert invite["final_score"] - plain["final_score"] == pytest.approx(0.10 * 100 + 0.10 * 40, abs=0.11)


# ── Digest grouping ───────────────────────────────────────────────────────

@patch("notify._send_telegram", return_value=True)
def test_telegram_sends_one_group_per_bucket(mock_send, config, monkeypatch):
    from notify import send_telegram
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "c")
    jobs = [dict(_ranked(title="A", url="https://x/a"), final_score=80, bucket="apply_today", honest_gap="No paid SQL"),
            dict(_ranked(title="B", url="https://x/b"), final_score=65, bucket="worth_a_look"),
            dict(_ranked(title="C", url="https://x/c"), final_score=66, bucket="stretch", exp_band="3-6 yrs")]
    assert send_telegram(jobs, config)
    sent = [call.args[2] for call in mock_send.call_args_list]
    assert len(sent) == 3
    assert "Apply today" in sent[0][0] and "Gap: No paid SQL" in sent[0][0] and "📊 80" in sent[0][0]
    assert "Stretch band" in sent[2][0] and "3-6 yrs" in sent[2][0]


def test_thresholds_relax_when_ai_scoring_missing(config):
    job = _ranked(title="Rule only", relevance_score=62)   # no ai_score on any job
    sent = rank_jobs([job], config)
    assert sent and sent[0]["bucket"] in ("apply_today", "worth_a_look")
