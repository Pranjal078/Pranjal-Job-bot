"""
notify.py — Send the job digest via Telegram (primary) or SMTP email (fallback).

Telegram limits:
  - Max message length: 4096 characters
  - HTML parse mode supported
  - Rate limit: ~30 messages/second to same chat (well within our needs)

Format:
  🔔 Job Alert Digest — <date>
  Found <N> new listings

  [Source Group]
  • <Title> @ <Company>
    📍 <Location>  💰 <Comp or —>  📅 <date>
    🔗 <URL>
"""

import asyncio
import logging
import os
import smtplib
import time
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

logger = logging.getLogger(__name__)

MAX_TG_MSG_LEN = 4000  # Conservative limit (4096 minus header overhead)


# ─────────────────────────────────────────────────────────────────────────────
# Formatting
# ─────────────────────────────────────────────────────────────────────────────

def _escape_html(text: str) -> str:
    """Escape characters that are special in Telegram HTML mode."""
    return (
        text
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def lane_label(job: dict) -> str:
    """'Lane A · AI consulting and FinOps (A 82 / B 40)', or '' if untagged."""
    lane = job.get("lane")
    if not lane:
        return ""
    label = f"Lane {lane}"
    if job.get("lane_name"):
        label += f" · {job['lane_name']}"
    ai = job.get("ai_lane_scores")
    if ai and "A" in ai and "B" in ai:
        label += f" (A {ai['A']} / B {ai['B']})"
    return label


def _is_company_job(job: dict) -> bool:
    """Check if a job is from a direct company career page."""
    src = job.get("source", "")
    return (
        src.endswith("Careers")
        or src == "Company Careers"
        or bool(job.get("is_company_career"))
    )


def _format_job_html(job: dict) -> str:
    """Format a single job as an HTML snippet for Telegram."""
    title = _escape_html(job.get("title", "Untitled"))
    company = _escape_html(job.get("company", "Unknown"))
    location = _escape_html(job.get("location", "—"))
    url = job.get("url", "#")
    source = _escape_html(job.get("source", ""))
    comp = job.get("comp_if_available")
    comp_str = _escape_html(comp) if comp else "—"
    flagged = "💰✅ " if job.get("comp_flagged") else ""
    visa_badge = "✈️ <b>[Visa/Relocation]</b> " if job.get("visa_flagged") else ""
    highlight_badge = "⭐ " if job.get("highlighted") else ""
    posted = job.get("posted_date", "")
    if posted:
        try:
            posted = datetime.fromisoformat(posted).strftime("%b %d")
        except Exception:
            posted = posted[:10]

    return (
        f'• {highlight_badge}{visa_badge}<b><a href="{url}">{title}</a></b> @ {company}\n'
        f'  📍 {location}  {flagged}💰 {comp_str}  📅 {posted}\n'
        + (f'  🎯 {_escape_html(lane_label(job))}\n' if lane_label(job) else "")
        + (f'  {_escape_html(_match_line(job))}\n' if _match_line(job) else "")
        + (f'  🤖 {_escape_html(job["ai_reason"])}\n' if job.get("ai_reason") else "")
        + (f'  ⚠️ Gap: {_escape_html(job["honest_gap"])}\n' if job.get("honest_gap") else "")
    )


def _match_line(job: dict) -> str:
    """'📊 82 · Bengaluru · 2-4 yrs · ★ target · 📄 HSBC resume' — empty for unranked jobs."""
    if "final_score" not in job:
        return ""
    parts = [f"📊 {job['final_score']:.0f}"]
    if job.get("city"):
        parts.append(job["city"])
    if job.get("exp_band"):
        parts.append(job["exp_band"])
    if job.get("recruiter_invite"):
        parts.append("✉️ recruiter invite")
    elif job.get("target_company"):
        parts.append("★ target")
    if job.get("resume_variant"):
        parts.append(f"📄 {job['resume_variant']} resume")
    if job.get("source"):
        parts.append(f"via {job['source']}")
    return " · ".join(parts)


def _format_job_plain(job: dict) -> str:
    """Plain-text format for email fallback."""
    title = job.get("title", "Untitled")
    company = job.get("company", "Unknown")
    location = job.get("location", "—")
    url = job.get("url", "#")
    comp = job.get("comp_if_available") or "—"
    flagged = " ✅ COMP≥FLOOR" if job.get("comp_flagged") else ""
    visa_badge = " ✈️ [VISA/RELOCATION]" if job.get("visa_flagged") else ""
    highlight_badge = "⭐ [TOP MATCH] " if job.get("highlighted") else ""
    posted = job.get("posted_date", "")[:10]
    return (
        f"• {highlight_badge}{title} @ {company}{visa_badge}\n"
        f"  📍 {location}  💰 {comp}{flagged}  📅 {posted}\n"
        + (f"  🎯 {lane_label(job)}\n" if lane_label(job) else "")
        + (f"  🤖 {job['ai_reason']}\n" if job.get("ai_reason") else "")
        + f"  {url}\n"
    )


BUCKETS = [
    ("apply_today", "Apply today", "🎯"),
    ("worth_a_look", "Worth a look", "👀"),
    ("stretch", "Stretch band (above 4 yrs)", "🧗"),
]


def _build_messages_for_group(jobs: list[dict], group_title: str, group_icon: str, max_per_msg: int = 10,
                              by_source: bool = True) -> list[str]:
    """
    Split jobs of a specific category into paginated Telegram-safe HTML message strings.
    """
    if not jobs:
        return []

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    header = (
        f"{group_icon} <b>{group_title} Digest</b> — {now_str}\n"
        f"📋 {len(jobs)} new listing(s) found\n\n"
    )

    # Group by source (ranked buckets keep score order in one section instead)
    groups: dict[str, list[dict]] = {}
    for job in jobs:
        src = job.get("source", "Other") if by_source else ""
        groups.setdefault(src, []).append(job)

    messages = []
    current_msg = header
    chunk_count = 0

    for source, source_jobs in groups.items():
        section_header = f"<b>── {_escape_html(source)} ──</b>\n" if source else ""
        if len(current_msg) + len(section_header) > MAX_TG_MSG_LEN:
            messages.append(current_msg.strip())
            current_msg = section_header
        else:
            current_msg += section_header

        for job in source_jobs:
            job_text = _format_job_html(job)
            if len(current_msg) + len(job_text) > MAX_TG_MSG_LEN:
                messages.append(current_msg.strip())
                current_msg = job_text
            else:
                current_msg += job_text
            chunk_count += 1

        current_msg += "\n"

    if current_msg.strip():
        messages.append(current_msg.strip())

    # Add page numbers if multiple messages
    if len(messages) > 1:
        messages = [
            f"({i+1}/{len(messages)}) {msg}" for i, msg in enumerate(messages)
        ]

    return messages


def _build_messages(jobs: list[dict], max_per_msg: int = 10) -> list[str]:
    """
    Default combined message builder for backward compatibility.
    """
    return _build_messages_for_group(jobs, "Job Alert", "🔔", max_per_msg=max_per_msg)


# ─────────────────────────────────────────────────────────────────────────────
# Telegram sender
# ─────────────────────────────────────────────────────────────────────────────

def _send_telegram(token: str, chat_id: str, messages: list[str]) -> bool:
    """Send paginated messages via Telegram Bot HTTP API with retries."""
    import requests
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    success = True
    for i, msg in enumerate(messages):
        logger.debug("Sending Telegram message %d/%d...", i + 1, len(messages))
        msg_sent = False
        payload = {
            "chat_id": chat_id,
            "text": msg,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        for attempt in range(1, 4):
            try:
                resp = requests.post(url, json=payload, timeout=20)
                resp.raise_for_status()
                logger.info("Telegram message %d/%d successfully sent (HTTP %d).", i + 1, len(messages), resp.status_code)
                msg_sent = True
                break
            except Exception as e:
                logger.warning("Telegram send attempt %d/3 failed: %s", attempt, e)
                if attempt < 3:
                    time.sleep(2.0 * attempt)
        if not msg_sent:
            logger.error("Telegram send failed after 3 attempts for message %d/%d", i + 1, len(messages))
            success = False
    return success


def send_telegram(jobs: list[dict], config: dict) -> bool:
    """
    Send the job digest via Telegram, split into two separate messages:
      1. 🏢 Company Career Pages
      2. 🌐 Job Platforms

    Args:
        jobs:   Filtered list of new job dicts.
        config: Full parsed config.yaml dict.

    Returns:
        True if all messages sent successfully.
    """
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")

    if not token or not chat_id:
        logger.warning("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set. Skipping Telegram notification.")
        return False

    if not jobs:
        logger.info("No new jobs to notify about.")
        return True

    tg_config = config.get("notification", {}).get("telegram", {})
    max_per_msg = tg_config.get("max_jobs_per_message", 10)

    all_success = True

    # Ranked digest (rank.py): one message group per bucket, best first.
    if any("bucket" in j for j in jobs):
        for bucket, title, icon in BUCKETS:
            group = [j for j in jobs if j.get("bucket") == bucket]
            if group:
                logger.info("Sending '%s' digest (%d jobs)...", title, len(group))
                msgs = _build_messages_for_group(group, group_title=title, group_icon=icon,
                                                 max_per_msg=max_per_msg, by_source=False)
                if not _send_telegram(token, chat_id, msgs):
                    all_success = False
        return all_success

    company_jobs = [j for j in jobs if _is_company_job(j)]
    platform_jobs = [j for j in jobs if not _is_company_job(j)]

    # 1. Company Career Pages Digest
    if company_jobs:
        logger.info("Sending Company Career Pages digest (%d jobs)...", len(company_jobs))
        c_msgs = _build_messages_for_group(
            company_jobs,
            group_title="Company Career Pages",
            group_icon="🏢",
            max_per_msg=max_per_msg,
        )
        if not _send_telegram(token, chat_id, c_msgs):
            all_success = False

    # 2. Job Platforms Digest
    if platform_jobs:
        logger.info("Sending Job Platforms digest (%d jobs)...", len(platform_jobs))
        p_msgs = _build_messages_for_group(
            platform_jobs,
            group_title="Job Platforms",
            group_icon="🌐",
            max_per_msg=max_per_msg,
        )
        if not _send_telegram(token, chat_id, p_msgs):
            all_success = False

    return all_success


# ─────────────────────────────────────────────────────────────────────────────
# Email fallback
# ─────────────────────────────────────────────────────────────────────────────

def send_email(jobs: list[dict], config: dict) -> bool:
    """
    Send the job digest via SMTP email (fallback).

    Args:
        jobs:   Filtered list of new job dicts.
        config: Full parsed config.yaml dict.

    Returns:
        True if email sent successfully.
    """
    email_config = config.get("notification", {}).get("email", {})
    smtp_host = email_config.get("smtp_host", "smtp.gmail.com")
    smtp_port = int(email_config.get("smtp_port", 587))
    from_addr = email_config.get("from_addr") or os.environ.get("SMTP_USER", "")
    to_addr = email_config.get("to_addr") or os.environ.get("SMTP_TO", from_addr)
    smtp_user = os.environ.get("SMTP_USER", "")
    smtp_pass = os.environ.get("SMTP_PASSWORD", "")

    if not smtp_user or not smtp_pass:
        logger.warning("SMTP credentials not set. Skipping email notification.")
        return False

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    subject = f"Job Alert Digest — {now_str} ({len(jobs)} new listings)"

    # Plain text body
    plain = f"Job Alert Digest — {now_str}\n{len(jobs)} new listing(s)\n\n"
    by_source: dict[str, list] = {}
    for job in jobs:
        by_source.setdefault(job.get("source", "Other"), []).append(job)

    for source, source_jobs in by_source.items():
        plain += f"── {source} ──\n"
        for job in source_jobs:
            plain += _format_job_plain(job) + "\n"
        plain += "\n"

    # HTML body
    html_parts = [
        "<html><body>",
        f"<h2>🔔 Job Alert Digest — {now_str}</h2>",
        f"<p><strong>{len(jobs)} new listing(s)</strong></p>",
    ]
    for source, source_jobs in by_source.items():
        html_parts.append(f"<h3>{_escape_html(source)}</h3><ul>")
        for job in source_jobs:
            title = _escape_html(job.get("title", ""))
            company = _escape_html(job.get("company", ""))
            location = _escape_html(job.get("location", "—"))
            url = job.get("url", "#")
            comp = _escape_html(job.get("comp_if_available") or "—")
            flagged = " ✅" if job.get("comp_flagged") else ""
            posted = job.get("posted_date", "")[:10]
            html_parts.append(
                f'<li><a href="{url}"><strong>{title}</strong></a> @ {company}<br>'
                f'📍 {location} &nbsp; 💰 {comp}{flagged} &nbsp; 📅 {posted}'
                + (f'<br>🎯 {_escape_html(lane_label(job))}' if lane_label(job) else "")
                + '</li>'
            )
        html_parts.append("</ul>")
    html_parts.append("</body></html>")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.attach(MIMEText(plain, "plain"))
    msg.attach(MIMEText("\n".join(html_parts), "html"))

    try:
        with smtplib.SMTP(smtp_host, smtp_port) as server:
            server.ehlo()
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.sendmail(from_addr, to_addr, msg.as_string())
        logger.info("Email digest sent to %s", to_addr)
        return True
    except Exception as e:
        logger.error("Email send failed: %s", e)
        return False


# ─────────────────────────────────────────────────────────────────────────────
# Public dispatcher
# ─────────────────────────────────────────────────────────────────────────────

def notify(jobs: list[dict], config: dict, dry_run: bool = False) -> bool:
    """
    Send the digest via the configured channel.

    Args:
        jobs:    Filtered new job dicts.
        config:  Full parsed config.yaml dict.
        dry_run: If True, print to stdout only — no actual notifications sent.

    Returns:
        True if notification succeeded (or dry_run).
    """
    if not jobs:
        logger.info("No new jobs — nothing to notify.")
        return True

    if dry_run:
        _print_dry_run(jobs)
        return True

    channel = config.get("notification", {}).get("channel", "telegram")

    if channel == "telegram":
        success = send_telegram(jobs, config)
        if not success:
            logger.info("Telegram failed or unconfigured — trying email fallback...")
            return send_email(jobs, config)
        return success
    elif channel == "email":
        return send_email(jobs, config)
    else:
        logger.error("Unknown notification channel: '%s'. Use 'telegram' or 'email'.", channel)
        return False


def _print_dry_run(jobs: list[dict]):
    """Print a formatted digest to stdout (for --dry-run mode), split into 2 sections."""
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    print(f"\n{'='*60}")
    print(f"🔔 DRY RUN — Job Alert Digest — {now_str}")
    print(f"   {len(jobs)} new listing(s) found")
    print(f"{'='*60}")

    company_jobs = [j for j in jobs if _is_company_job(j)]
    platform_jobs = [j for j in jobs if not _is_company_job(j)]

    def _print_group(group_jobs: list[dict], group_title: str, icon: str):
        print(f"\n{icon} {group_title.upper()} ({len(group_jobs)} jobs)")
        print(f"{'-'*50}")
        by_source: dict[str, list] = {}
        for job in group_jobs:
            by_source.setdefault(job.get("source", "Other"), []).append(job)

        for source, s_jobs in by_source.items():
            print(f"\n── {source} ({len(s_jobs)} jobs) ──")
            for job in s_jobs:
                title = job.get("title", "Untitled")
                company = job.get("company", "Unknown")
                location = job.get("location", "—")
                url = job.get("url", "#")
                comp = job.get("comp_if_available") or "—"
                flagged = " ✅ COMP≥FLOOR" if job.get("comp_flagged") else ""
                star = " ⭐ [TOP MATCH]" if job.get("highlighted") else ""
                visa = " ✈️ [VISA/RELOCATION]" if job.get("visa_flagged") else ""
                score = job.get("relevance_score")
                score_str = f" [Score: {score:.0f}]" if score is not None else ""
                ai_reason = job.get("ai_reason", "")
                posted = job.get("posted_date", "")[:10]
                print(f"  •{star}{visa} {title} @ {company}{score_str}")
                if lane_label(job):
                    print(f"    🎯 {lane_label(job)}")
                if ai_reason:
                    print(f"    🤖 {ai_reason}")
                print(f"    📍 {location}  💰 {comp}{flagged}  📅 {posted}")
                print(f"    🔗 {url}")

    if company_jobs:
        _print_group(company_jobs, "Company Career Pages", "🏢")
    if platform_jobs:
        _print_group(platform_jobs, "Job Platforms", "🌐")

    print(f"\n{'='*60}\n")
