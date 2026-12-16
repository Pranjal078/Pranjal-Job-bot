"""Helpers for building raw RFC822 emails in tests."""

from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from unittest.mock import MagicMock
import base64


def make_raw_email(subject: str, html: str | None = None, text: str | None = None,
                   sender: str = "Naukri <jobalert@naukri.com>",
                   date: str = "Mon, 14 Dec 2026 09:30:00 +0530") -> bytes:
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = "me@example.com"
    msg["Date"] = date
    if text is not None:
        msg.attach(MIMEText(text, "plain", "utf-8"))
    if html is not None:
        msg.attach(MIMEText(html, "html", "utf-8"))
    return msg.as_bytes()


def make_gmail_service(messages: dict[str, bytes]) -> MagicMock:
    """A mock Gmail service whose list/get return the given {id: raw_bytes}."""
    service = MagicMock()
    msgs = service.users.return_value.messages.return_value
    msgs.list.return_value.execute.return_value = {"messages": [{"id": i} for i in messages]}

    def _get(userId, id, format):
        call = MagicMock()
        call.execute.return_value = {"raw": base64.urlsafe_b64encode(messages[id]).decode()}
        return call

    msgs.get.side_effect = _get
    return service
