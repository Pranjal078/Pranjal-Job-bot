"""
fetch/gmail_auth.py — Shared Google OAuth2 credentials + Gmail helpers.

Used by every module that reads Gmail (LinkedIn alerts, Naukri alerts,
application confirmations) and by the Google Sheets application logger.

The token is created once by `python setup_gmail.py`. It carries the scopes
granted at that time (Gmail read-only, and Sheets since the pipeline-sheet
feature). Credentials are loaded with the scopes stored in token.json rather
than a hard-coded subset, so refreshing the token for Gmail never strips the
Sheets scope from the file that later steps rely on.
"""

import base64
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime

logger = logging.getLogger(__name__)

GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"

_cached_creds = None


def token_path() -> str:
    return os.environ.get("GMAIL_TOKEN_PATH", "token.json")


def token_scopes(path: str | None = None) -> list[str]:
    """Return the scopes recorded in token.json (empty list if unreadable)."""
    path = path or token_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []
    scopes = data.get("scopes") or []
    if isinstance(scopes, str):
        scopes = scopes.split()
    return list(scopes)


def send_telegram_alert(message: str) -> None:
    """Send a plain Telegram alert (used for OAuth token problems)."""
    import requests as req
    try:
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
        if not token or not chat_id:
            logger.warning("Cannot send Telegram alert — TELEGRAM_BOT_TOKEN/CHAT_ID not set.")
            return
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        resp = req.post(url, json={"chat_id": chat_id, "text": message, "parse_mode": "HTML"}, timeout=10)
        resp.raise_for_status()
        logger.info("Token alert sent to Telegram.")
    except Exception as e:
        logger.error("Failed to send Telegram alert: %s", e)


def load_credentials():
    """
    Load (and refresh if needed) the OAuth2 credentials from token.json.

    Returns a google.oauth2.credentials.Credentials, or None if the token is
    missing or the Google libraries are unavailable. Raises RuntimeError if the
    refresh token has expired, after sending a Telegram alert.
    """
    global _cached_creds
    if _cached_creds is not None and _cached_creds.valid:
        return _cached_creds

    try:
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import Request
    except ImportError:
        logger.error("google-auth not installed. Run: pip install -r requirements.txt")
        return None

    path = token_path()
    if not os.path.exists(path):
        logger.warning("Gmail token not found at '%s'. Run `python setup_gmail.py` to authenticate.", path)
        return None

    scopes = token_scopes(path) or [GMAIL_READONLY_SCOPE]
    creds = Credentials.from_authorized_user_file(path, scopes=scopes)

    # In Google Cloud 'Testing' mode, refresh tokens expire 7 days after creation.
    # Warn on day 5-6 so there is time to re-authenticate.
    try:
        token_mtime = datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.utc)
        token_age = datetime.now(timezone.utc) - token_mtime
        if timedelta(days=5) <= token_age < timedelta(days=7):
            days_left = max(0, 7 - token_age.days)
            logger.warning("Gmail OAuth token is %d days old — sending Telegram alert.", token_age.days)
            send_telegram_alert(
                "⚠️ <b>Gmail OAuth Token Expiring Soon</b>\n\n"
                f"Your Gmail OAuth credentials were authenticated <b>{token_age.days} days ago</b>.\n"
                f"In Google Cloud 'Testing' mode, refresh tokens expire after 7 days (~<b>{days_left} day(s) left</b>).\n\n"
                "👉 Run <code>python bootstrap.py --token-only</code> on your machine "
                "(signs in again and updates the <code>GMAIL_TOKEN_JSON</code> secret)."
            )
    except Exception as age_err:
        logger.debug("Could not verify token file age: %s", age_err)

    if creds.expired and creds.refresh_token:
        logger.info("Gmail OAuth access token expired. Refreshing token...")
        try:
            creds.refresh(Request())
            with open(path, "w") as f:
                f.write(creds.to_json())
            logger.info("Gmail OAuth token successfully refreshed.")
        except Exception as refresh_err:
            logger.error("❌ CRITICAL: Gmail OAuth token refresh failed (%s). Re-run setup_gmail.py.", refresh_err)
            send_telegram_alert(
                "🚨 <b>CRITICAL: Gmail OAuth Token Expired</b>\n\n"
                f"Token refresh failed: <code>{refresh_err}</code>\n\n"
                "Google Cloud 'Testing' mode refresh tokens expire after 7 days.\n"
                "Gmail-based sources (LinkedIn, Naukri, application log) are <b>disabled</b> "
                "until you re-authenticate.\n\n"
                "👉 Run <code>python bootstrap.py --token-only</code> on your machine "
                "(signs in again and updates the <code>GMAIL_TOKEN_JSON</code> secret)."
            )
            raise RuntimeError("Gmail OAuth refresh token expired (Testing mode 7-day limit).")

    _cached_creds = creds
    return creds


def get_gmail_service():
    """Return a Gmail API service, or None if credentials are unavailable."""
    creds = load_credentials()
    if creds is None:
        return None
    from googleapiclient.discovery import build
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def get_sheets_service():
    """Return a Google Sheets API service, or None if unavailable / scope missing."""
    creds = load_credentials()
    if creds is None:
        return None
    if SHEETS_SCOPE not in token_scopes():
        logger.warning(
            "Gmail token has no Google Sheets scope. Re-run `python setup_gmail.py` "
            "and update the GMAIL_TOKEN_JSON secret to enable application logging."
        )
        return None
    from googleapiclient.discovery import build
    return build("sheets", "v4", credentials=creds, cache_discovery=False)


def search_raw_messages(service, query: str, max_results: int = 20) -> list[tuple[str, bytes]]:
    """Return (message_id, raw RFC822 bytes) for messages matching a Gmail query."""
    result = service.users().messages().list(userId="me", q=query, maxResults=max_results).execute()
    out = []
    for meta in result.get("messages", []) or []:
        msg = service.users().messages().get(userId="me", id=meta["id"], format="raw").execute()
        out.append((meta["id"], base64.urlsafe_b64decode(msg["raw"].encode("UTF-8"))))
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Raw email helpers
# ─────────────────────────────────────────────────────────────────────────────

def extract_html_body(raw_bytes: bytes) -> str:
    """Return the text/html part of a raw RFC822 email ('' if none)."""
    return _extract_part(raw_bytes, "text/html")


def extract_text_body(raw_bytes: bytes) -> str:
    """Return the text/plain part of a raw RFC822 email ('' if none)."""
    return _extract_part(raw_bytes, "text/plain")


def _extract_part(raw_bytes: bytes, content_type: str) -> str:
    msg = message_from_bytes(raw_bytes)
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        if part.get_content_type() == content_type:
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            return payload.decode(charset, errors="replace")
    return ""


def get_header(raw_bytes: bytes, name: str) -> str:
    """Return a decoded header value ('' if absent)."""
    msg = message_from_bytes(raw_bytes)
    value = msg.get(name, "")
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value))).strip()
    except Exception:
        return str(value).strip()


def get_email_date(raw_bytes: bytes) -> str:
    """Return the Date header as ISO 8601 (now, if missing or unparseable)."""
    date_str = get_header(raw_bytes, "Date")
    if date_str:
        try:
            return parsedate_to_datetime(date_str).isoformat()
        except Exception:
            pass
    return datetime.now(timezone.utc).isoformat()
