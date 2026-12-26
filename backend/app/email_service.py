from __future__ import annotations

import email
import imaplib
import logging
import re
import smtplib
import threading
import uuid
from email.header import decode_header
from email.message import EmailMessage
from email.utils import parseaddr
from typing import Any

from .config import settings
from .models import InboundEmailPayload

logger = logging.getLogger(__name__)


def make_message_id(invoice_no: str, chase_cycle: int, step: int) -> str:
    domain = "followup-agent.local"
    if settings.gmail_user and "@" in settings.gmail_user:
        domain = settings.gmail_user.split("@", 1)[1]
    token = uuid.uuid4().hex[:8]
    return f"<{invoice_no.lower()}-c{chase_cycle}-s{step}-{token}@{domain}>"


def send_email_sync(
    *,
    to_email: str,
    subject: str,
    body: str,
    message_id: str,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> dict[str, Any]:
    """
    Sends a real email via Gmail SMTP (STARTTLS) when EMAIL_DRY_RUN is false and
    credentials are configured; otherwise records a dry-run send cleanly.
    """
    from_email = settings.gmail_user or "accounts-receivable@followup-agent.local"

    if settings.email_dry_run or not (settings.gmail_user and settings.gmail_app_password):
        logger.info(
            "[DRY-RUN EMAIL] To=%s | Subject=%s | Message-ID=%s",
            to_email,
            subject,
            message_id,
        )
        return {
            "mode": "dry_run",
            "from_email": from_email,
            "to_email": to_email,
            "message_id": message_id,
        }

    msg = EmailMessage()
    msg["From"] = from_email
    msg["To"] = to_email
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    elif in_reply_to:
        msg["References"] = in_reply_to
    msg.set_content(body)

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20) as smtp:
        smtp.ehlo()
        smtp.starttls()
        smtp.ehlo()
        smtp.login(settings.gmail_user, settings.gmail_app_password)
        smtp.send_message(msg)

    logger.info("[SMTP SENT] To=%s | Subject=%s | Message-ID=%s", to_email, subject, message_id)
    return {
        "mode": "smtp",
        "from_email": from_email,
        "to_email": to_email,
        "message_id": message_id,
    }


def _decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    parts = decode_header(value)
    decoded: list[str] = []
    for raw, charset in parts:
        if isinstance(raw, bytes):
            decoded.append(raw.decode(charset or "utf-8", errors="replace"))
        else:
            decoded.append(raw)
    return "".join(decoded).strip()


def _extract_plain_body(msg: email.message.Message) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition", ""))
            if ctype == "text/plain" and "attachment" not in disp.lower():
                payload = part.get_payload(decode=True)
                if payload is not None:
                    charset = part.get_content_charset() or "utf-8"
                    return payload.decode(charset, errors="replace")
    payload = msg.get_payload(decode=True)
    if payload is not None:
        charset = msg.get_content_charset() or "utf-8"
        return payload.decode(charset, errors="replace")
    return str(msg.get_payload() or "")


def strip_quoted_reply(body: str) -> str:
    """Removes common Gmail/Outlook quoted thread trailers so the LLM focuses on the new reply."""
    lines = body.replace("\r\n", "\n").split("\n")
    cleaned: list[str] = []
    for line in lines:
        stripped = line.strip()
        if re.match(r"^On .+ wrote:$", stripped):
            break
        if stripped.startswith("-----Original Message-----"):
            break
        if stripped.startswith("From:") and any(
            l.strip().startswith("Sent:") for l in lines[len(cleaned) : len(cleaned) + 4]
        ):
            break
        if stripped.startswith(">"):
            continue
        cleaned.append(line)
    result = "\n".join(cleaned).strip()
    return result or body.strip()


class PersistentImapClient:
    """
    Maintains a single persistent Gmail IMAP SSL connection across polls,
    avoiding repeated SSL handshakes & logins that trigger Gmail EOF throttling.
    Automatically reconnects if the socket drops or times out.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._mail: imaplib.IMAP4_SSL | None = None

    def _connect(self) -> imaplib.IMAP4_SSL:
        self._disconnect()
        mail = imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port, timeout=15)
        mail.login(settings.gmail_user, settings.gmail_app_password)
        mail.select("INBOX")
        self._mail = mail
        logger.info("[IMAP] Connected persistent session to %s", settings.imap_host)
        return mail

    def _disconnect(self) -> None:
        if self._mail is not None:
            try:
                self._mail.logout()
            except Exception:
                pass
            self._mail = None

    def _ensure_connected(self) -> imaplib.IMAP4_SSL:
        if self._mail is not None:
            try:
                typ, _ = self._mail.noop()
                if typ == "OK":
                    return self._mail
            except Exception:
                pass
        return self._connect()

    def close(self) -> None:
        with self._lock:
            self._disconnect()

    def fetch_unseen(self) -> list[InboundEmailPayload]:
        if settings.email_dry_run or not (settings.gmail_user and settings.gmail_app_password):
            return []

        with self._lock:
            for attempt in range(2):
                try:
                    mail = self._ensure_connected()
                    mail.select("INBOX")
                    status, data = mail.search(None, "UNSEEN")
                    if status != "OK" or not data or not data[0]:
                        return []

                    results: list[InboundEmailPayload] = []
                    for num in data[0].split():
                        typ, msg_data = mail.fetch(num, "(RFC822)")
                        if typ != "OK" or not msg_data:
                            continue
                        raw_bytes = None
                        for part in msg_data:
                            if isinstance(part, tuple) and len(part) >= 2:
                                raw_bytes = part[1]
                                break
                        if not raw_bytes:
                            continue

                        msg = email.message_from_bytes(raw_bytes)
                        _, from_addr = parseaddr(_decode_mime_header(msg.get("From")))
                        _, to_addr = parseaddr(_decode_mime_header(msg.get("To")))

                        if from_addr.lower() == settings.gmail_user.lower():
                            continue

                        subject = _decode_mime_header(msg.get("Subject"))
                        body = strip_quoted_reply(_extract_plain_body(msg))
                        message_id = (msg.get("Message-ID") or "").strip() or None
                        in_reply_to = (msg.get("In-Reply-To") or "").strip() or None
                        references = (msg.get("References") or "").strip() or None

                        results.append(
                            InboundEmailPayload(
                                from_email=from_addr,
                                to_email=to_addr or settings.gmail_user,
                                subject=subject,
                                body=body,
                                message_id=message_id,
                                in_reply_to=in_reply_to,
                                references=references,
                            )
                        )
                        mail.store(num, "+FLAGS", "\\Seen")

                    if results:
                        logger.info("[IMAP] Fetched %d unseen email(s)", len(results))
                    return results

                except (imaplib.IMAP4.abort, OSError, TimeoutError) as exc:
                    self._disconnect()
                    if attempt == 0:
                        continue
                    logger.warning("[IMAP] Connection dropped (%s) — will retry next poll", exc)
                    return []
                except Exception:
                    self._disconnect()
                    logger.exception("[IMAP] Unexpected error polling Gmail IMAP")
                    return []
        return []


imap_client = PersistentImapClient()


def fetch_unseen_emails_sync() -> list[InboundEmailPayload]:
    """Fetches unseen inbound messages using the persistent IMAP session."""
    return imap_client.fetch_unseen()
