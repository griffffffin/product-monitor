import asyncio
import logging
import smtplib
import unicodedata
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape
from itertools import groupby
from typing import Any, Dict, Iterable, List, Optional, Tuple

# Per socket operation. Without one, a stalled SMTP server would hold the
# sending thread forever - and with it a shutdown, since asyncio.run() waits
# for the executor's threads before the process can exit.
SMTP_TIMEOUT_SECONDS = 20


def _normalized(text: str) -> List[Tuple[str, int]]:
    """Each character of BaseScraper.normalize_text(text), with the index of the
    character of text it came from."""
    return [
        (lower, i)
        for i, char in enumerate(text)
        for part in unicodedata.normalize("NFD", char)
        if unicodedata.category(part) != "Mn"
        for lower in part.lower()
    ]


def bold_terms(title: str, terms: Iterable[str]) -> str:
    """The title as HTML, with every occurrence of the search terms in bold. They
    are found the way the searches match them: regardless of case and accents."""
    normalized = _normalized(title)
    text = "".join(char for char, _ in normalized)
    bold = [False] * len(title)
    for term in terms:
        wanted = "".join(char for char, _ in _normalized(term))
        start = text.find(wanted) if wanted else -1
        while start >= 0:
            first, last = normalized[start][1], normalized[start + len(wanted) - 1][1]
            bold[first : last + 1] = [True] * (last + 1 - first)
            start = text.find(wanted, start + 1)
    for i in range(1, len(title)):  # a separate accent goes with its letter
        if unicodedata.category(title[i]) == "Mn":
            bold[i] = bold[i - 1]

    html = ""
    for is_bold, run in groupby(zip(bold, title), key=lambda pair: pair[0]):
        part = escape("".join(char for _, char in run))
        html += f"<b>{part}</b>" if is_bold else part
    return html


def link_html(url: str) -> str:
    shown = escape(url)
    return f'<a href="{shown}">{shown}</a>' if url.startswith(("https://", "http://")) else shown


class EmailNotifier:
    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self._connection_pool = None

    async def send_notification(self, subject: str, body: str, html: Optional[str] = None) -> bool:
        """Async email send in a thread pool"""
        loop = asyncio.get_event_loop()
        try:
            result = await loop.run_in_executor(None, self._send_email_sync, subject, body, html)
            return result
        except Exception as e:
            logging.error(f"Email küldési hiba: {e}")
            return False

    def _send_email_sync(self, subject: str, body: str, html: Optional[str] = None) -> bool:
        """Sync email send. With html, the mail holds both versions and the mail
        client picks one."""
        try:
            message = MIMEMultipart("mixed" if html is None else "alternative")
            message["From"] = self.config["sender_email"]
            message["To"] = self.config["recipient_email"]
            message["Subject"] = subject
            message.attach(MIMEText(body, "plain", "utf-8"))
            if html is not None:
                message.attach(MIMEText(html, "html", "utf-8"))  # the preferred one goes last

            with smtplib.SMTP(
                self.config["smtp_server"], self.config["smtp_port"], timeout=SMTP_TIMEOUT_SECONDS
            ) as server:
                server.starttls()
                server.login(self.config["sender_email"], self.config["sender_password"])
                server.send_message(message)
            return True
        except Exception as e:
            logging.error(f"Email küldési hiba: {e}")
            return False
