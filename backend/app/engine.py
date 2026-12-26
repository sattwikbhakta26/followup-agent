from __future__ import annotations

import asyncio
import json
import logging
import smtplib
import sqlite3
from datetime import datetime, timezone
from typing import Any

from .config import settings
from .db import db_session, log_activity, parse_json_col, utc_now_iso, utc_now_ms
from .email_service import make_message_id, send_email_sync
from .events import broadcaster
from .models import ExtractedInvoiceAction, HumanActionRequest
from .seed import load_playbook, resolve_customer_email

logger = logging.getLogger(__name__)

MAX_SMTP_ATTEMPTS = 3
SMTP_BACKOFF_MS = (30_000, 120_000, 300_000)


class SmtpCircuitBreaker:
    """
    Trips after consecutive provider-wide SMTP/network/auth failures so a global
    outage pauses outbound sends with one UI banner instead of flooding Needs attention.
    """

    def __init__(self, threshold: int = 3) -> None:
        self.threshold = threshold
        self.consecutive_failures = 0
        self.is_open = False
        self.opened_at: str | None = None
        self.last_error: str | None = None

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.is_open = False
        self.opened_at = None
        self.last_error = None

    def record_provider_failure(self, err: str) -> bool:
        """Returns True if this failure just tripped the circuit open."""
        self.consecutive_failures += 1
        self.last_error = err
        if not self.is_open and self.consecutive_failures >= self.threshold:
            self.is_open = True
            self.opened_at = utc_now_iso()
            logger.error(
                "[SMTP-CIRCUIT] OPEN after %d consecutive failures: %s",
                self.consecutive_failures,
                err,
            )
            return True
        return False

    def reset(self) -> None:
        self.record_success()
        logger.info("[SMTP-CIRCUIT] Reset to CLOSED — resuming outbound sends")

    def snapshot(self) -> dict[str, Any]:
        return {
            "is_open": self.is_open,
            "consecutive_failures": self.consecutive_failures,
            "threshold": self.threshold,
            "opened_at": self.opened_at,
            "last_error": self.last_error,
        }


smtp_circuit = SmtpCircuitBreaker(threshold=3)


def _add_tag(conn: sqlite3.Connection, invoice_id: int, tag: str) -> list[str]:
    row = conn.execute("SELECT tags_json FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    tags: list[str] = parse_json_col(row["tags_json"], []) if row else []
    if tag and tag not in tags:
        tags.append(tag)
        conn.execute(
            "UPDATE invoices SET tags_json = ? WHERE id = ?",
            (json.dumps(tags), invoice_id),
        )
    return tags


def _compute_promise_wake_ms(promised_date_iso: str | None) -> int:
    """
    Converts a promised YYYY-MM-DD date into a wake-up Unix ms timestamp.
    When MS_PER_DAY < real day (demo mode), scales the days-from-today delta by MS_PER_DAY
    so overdue promise escalations can be tested in minutes instead of weeks.
    """
    now_ms = utc_now_ms()
    if not promised_date_iso:
        # Fallback: 3 scaled days
        return now_ms + 3 * settings.ms_per_day

    try:
        target_dt = datetime.strptime(promised_date_iso[:10], "%Y-%m-%d").replace(
            hour=23, minute=59, second=59, tzinfo=timezone.utc
        )
    except ValueError:
        return now_ms + 3 * settings.ms_per_day

    today_dt = datetime.now(timezone.utc)
    delta_days = (target_dt.date() - today_dt.date()).days
    if delta_days <= 0:
        return now_ms + settings.ms_per_day

    if settings.ms_per_day >= 86_400_000:
        return int(target_dt.timestamp() * 1000)

    # Demo scaling: cap at 7 scaled days so demos stay snappy
    scaled_days = min(delta_days, 7)
    return now_ms + scaled_days * settings.ms_per_day


def _render_template(step_def: dict[str, Any], inv: dict[str, Any]) -> tuple[str, str]:
    remaining = max(0, int(inv["amount_inr"]) - int(inv.get("paid_amount") or 0))
    values = {
        "contact_name": inv["contact_name"],
        "customer": inv["customer_name"],
        "invoice_no": inv["invoice_no"],
        "amount_inr": f"{remaining:,}",
        "due_date": inv["due_date"],
    }
    subject = step_def["subject"].format(**values)
    body = step_def["body"].format(**values)
    return subject, body


def _send_playbook_step(
    conn: sqlite3.Connection,
    inv: dict[str, Any],
    playbook: list[dict[str, Any]],
    next_step_num: int,
) -> bool:
    """
    Idempotently sends one playbook step for an invoice.
    Uses UNIQUE(invoice_id, chase_cycle, playbook_step) on outbox_sends to guarantee
    a crash or restart can never double-send the same email.
    """
    step_def = next((s for s in playbook if int(s["step"]) == next_step_num), None)
    if not step_def:
        return False

    invoice_id = int(inv["id"])
    chase_cycle = int(inv["chase_cycle"])
    msg_id = make_message_id(inv["invoice_no"], chase_cycle, next_step_num)

    # Atomic idempotency lock before touching SMTP:
    # - 'sent' / 'sending' rows block duplicate sends (and self-heal invoice state if 'sent')
    # - 'failed' rows from a prior SMTP error can be retried up to MAX_SMTP_ATTEMPTS
    existing_outbox = conn.execute(
        """
        SELECT status, attempt_count FROM outbox_sends
        WHERE invoice_id = ? AND chase_cycle = ? AND playbook_step = ?
        """,
        (invoice_id, chase_cycle, next_step_num),
    ).fetchone()

    attempt_num = 1
    if existing_outbox:
        if existing_outbox["status"] == "failed":
            attempt_num = int(existing_outbox["attempt_count"] or 1) + 1
            conn.execute(
                """
                UPDATE outbox_sends
                SET status = 'sending', message_id = ?, error = NULL, attempt_count = ?
                WHERE invoice_id = ? AND chase_cycle = ? AND playbook_step = ?
                """,
                (msg_id, attempt_num, invoice_id, chase_cycle, next_step_num),
            )
        else:
            logger.warning(
                "Outbox already %s for %s cycle=%s step=%s — self-healing invoice state",
                existing_outbox["status"],
                inv["invoice_no"],
                chase_cycle,
                next_step_num,
            )
            following_step = next(
                (s for s in playbook if int(s["step"]) == next_step_num + 1), None
            )
            now_ms_heal = utc_now_ms()
            if following_step:
                day_diff = max(1, int(following_step["day"]) - int(step_def["day"]))
                healed_next = now_ms_heal + day_diff * settings.ms_per_day
            else:
                healed_next = now_ms_heal + settings.final_wait_days * settings.ms_per_day
            conn.execute(
                """
                UPDATE invoices
                SET current_step = MAX(current_step, ?),
                    next_action_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (next_step_num, healed_next, utc_now_iso(), invoice_id),
            )
            return False
    else:
        try:
            conn.execute(
                """
                INSERT INTO outbox_sends (invoice_id, chase_cycle, playbook_step, message_id, status, attempt_count)
                VALUES (?, ?, ?, ?, 'sending', 1)
                """,
                (invoice_id, chase_cycle, next_step_num, msg_id),
            )
        except sqlite3.IntegrityError:
            logger.warning(
                "Skipping concurrent duplicate outbox send for %s cycle=%s step=%s",
                inv["invoice_no"],
                chase_cycle,
                next_step_num,
            )
            return False

    # Find prior outbound message_id for clean email threading
    prev_msg = conn.execute(
        """
        SELECT m.message_id FROM messages m
        JOIN invoice_messages im ON im.message_id = m.id
        WHERE im.invoice_id = ? AND m.direction = 'outbound'
        ORDER BY m.id ASC
        """,
        (invoice_id,),
    ).fetchall()
    prev_ids = [r["message_id"] for r in prev_msg if r["message_id"]]
    in_reply_to = prev_ids[-1] if prev_ids else None
    references = " ".join(prev_ids) if prev_ids else None

    subject, body = _render_template(step_def, inv)
    to_email = resolve_customer_email(
        inv["contact_email"], inv["test_email"], inv["customer_name"]
    )

    try:
        send_res = send_email_sync(
            to_email=to_email,
            subject=subject,
            body=body,
            message_id=msg_id,
            in_reply_to=in_reply_to,
            references=references,
        )
        smtp_circuit.record_success()
    except Exception as exc:
        err_str = str(exc)
        is_recipient_bounce = isinstance(exc, smtplib.SMTPRecipientsRefused)
        conn.execute(
            """
            UPDATE outbox_sends SET status = 'failed', error = ?
            WHERE invoice_id = ? AND chase_cycle = ? AND playbook_step = ?
            """,
            (err_str, invoice_id, chase_cycle, next_step_num),
        )

        # Provider-wide / auth / network errors feed the global circuit breaker
        if not is_recipient_bounce:
            tripped = smtp_circuit.record_provider_failure(err_str)
            if tripped:
                log_activity(
                    conn,
                    invoice_id=None,
                    actor="system",
                    event_type="smtp_circuit_opened",
                    reason=f"SMTP circuit breaker OPEN after {smtp_circuit.consecutive_failures} consecutive failures ({err_str}) — pausing outbound sends.",
                    metadata=smtp_circuit.snapshot(),
                )
                broadcaster.publish("update", {"source": "smtp_circuit_opened"})

        # Permanent bounce or exhausted per-invoice retries -> hand off to Human (unless global circuit just opened)
        if is_recipient_bounce or (attempt_num >= MAX_SMTP_ATTEMPTS and not smtp_circuit.is_open):
            conn.execute(
                """
                UPDATE invoices
                SET status = 'needs_attention',
                    attention_reason = 'delivery_failed',
                    next_action_at = NULL,
                    last_reply_summary = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (f"Email delivery failed to {to_email}: {err_str[:180]}", utc_now_iso(), invoice_id),
            )
            _add_tag(conn, invoice_id, "delivery_failed")
            log_activity(
                conn,
                invoice_id=invoice_id,
                actor="agent",
                event_type="delivery_failed",
                from_status=inv["status"],
                to_status="needs_attention",
                reason=f"Handed off to human after {attempt_num} failed SMTP attempt(s) to {to_email}: {err_str}",
                metadata={"step": next_step_num, "to_email": to_email, "attempts": attempt_num},
            )
            broadcaster.publish("update", {"source": "delivery_failed", "invoice_id": invoice_id})
            return False

        # Otherwise back off exponentially (30s -> 2m -> 5m)
        backoff_ms = SMTP_BACKOFF_MS[min(attempt_num - 1, len(SMTP_BACKOFF_MS) - 1)]
        retry_at = utc_now_ms() + backoff_ms
        conn.execute(
            """
            UPDATE invoices SET next_action_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (retry_at, utc_now_iso(), invoice_id),
        )
        log_activity(
            conn,
            invoice_id=invoice_id,
            actor="agent",
            event_type="email_failed",
            from_status=inv["status"],
            to_status=inv["status"],
            reason=f"SMTP attempt {attempt_num}/{MAX_SMTP_ATTEMPTS} failed for Step {next_step_num} ({step_def['name']}): {err_str} — retrying in {backoff_ms // 1000}s",
            metadata={"step": next_step_num, "to_email": to_email, "attempt": attempt_num},
        )
        return False

    now_iso = utc_now_iso()
    now_ms = utc_now_ms()

    conn.execute(
        """
        UPDATE outbox_sends SET status = 'sent', sent_at = ?
        WHERE invoice_id = ? AND chase_cycle = ? AND playbook_step = ?
        """,
        (now_iso, invoice_id, chase_cycle, next_step_num),
    )

    cur = conn.execute(
        """
        INSERT INTO messages (
            customer_id, direction, message_id, in_reply_to, references_header,
            from_email, to_email, subject, body, created_at
        ) VALUES (?, 'outbound', ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            inv["customer_id"],
            msg_id,
            in_reply_to,
            references,
            send_res["from_email"],
            to_email,
            subject,
            body,
            now_iso,
        ),
    )
    conn.execute(
        "INSERT OR IGNORE INTO invoice_messages (invoice_id, message_id) VALUES (?, ?)",
        (invoice_id, int(cur.lastrowid)),
    )

    # Calculate next wake-up timestamp (next playbook step, or final grace wait)
    following_step = next((s for s in playbook if int(s["step"]) == next_step_num + 1), None)
    if following_step:
        day_diff = max(1, int(following_step["day"]) - int(step_def["day"]))
        next_action_at = now_ms + day_diff * settings.ms_per_day
    else:
        next_action_at = now_ms + settings.final_wait_days * settings.ms_per_day

    conn.execute(
        """
        UPDATE invoices
        SET status = 'chasing',
            attention_reason = NULL,
            current_step = ?,
            next_action_at = ?,
            updated_at = ?
        WHERE id = ?
        """,
        (next_step_num, next_action_at, now_iso, invoice_id),
    )

    log_activity(
        conn,
        invoice_id=invoice_id,
        actor="agent",
        event_type="email_sent",
        from_status=inv["status"],
        to_status="chasing",
        reason=f"Sent Step {next_step_num} ({step_def['name']}) to {to_email} [cycle {chase_cycle}]",
        metadata={
            "step": next_step_num,
            "step_name": step_def["name"],
            "chase_cycle": chase_cycle,
            "to_email": to_email,
            "subject": subject,
            "mode": send_res["mode"],
            "message_id": msg_id,
        },
    )
    return True


def start_chasing_invoices(invoice_ids: list[int] | None = None) -> dict[str, int]:
    """Starts chasing pending invoices (all pending if invoice_ids is None)."""
    now_ms = utc_now_ms()
    now_iso = utc_now_iso()
    started = 0

    with db_session() as conn:
        if invoice_ids:
            placeholders = ",".join("?" for _ in invoice_ids)
            rows = conn.execute(
                f"SELECT id, invoice_no, status, chase_cycle FROM invoices WHERE id IN ({placeholders})",
                invoice_ids,
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, invoice_no, status, chase_cycle FROM invoices WHERE status = 'pending'"
            ).fetchall()

        for row in rows:
            if row["status"] not in ("pending",):
                continue
            new_cycle = int(row["chase_cycle"]) + 1
            conn.execute(
                """
                UPDATE invoices
                SET status = 'chasing',
                    attention_reason = NULL,
                    chase_cycle = ?,
                    current_step = 0,
                    next_action_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (new_cycle, now_ms, now_iso, row["id"]),
            )
            log_activity(
                conn,
                invoice_id=int(row["id"]),
                actor="system",
                event_type="chasing_started",
                from_status=row["status"],
                to_status="chasing",
                reason=f"Started follow-up playbook cycle {new_cycle} for {row['invoice_no']}",
            )
            started += 1

    if started:
        broadcaster.publish("update", {"source": "chasing_started", "started": started})
    return {"started": started}


def process_due_invoices_sync() -> dict[str, int]:
    """
    Processes every invoice whose durable next_action_at <= now.
    Commits one invoice per transaction so API requests (/api/reset, human actions,
    inbound replies) never block behind a multi-email SMTP batch.
    """
    playbook = load_playbook()
    max_step = max((int(s["step"]) for s in playbook), default=3)
    now_ms = utc_now_ms()
    emails_sent = 0
    escalated = 0

    with db_session() as conn:
        due_ids = [
            int(r["id"])
            for r in conn.execute(
                """
                SELECT id FROM invoices
                WHERE status IN ('chasing', 'promised')
                  AND next_action_at IS NOT NULL
                  AND next_action_at <= ?
                ORDER BY next_action_at ASC
                """,
                (now_ms,),
            ).fetchall()
        ]

    for inv_id in due_ids:
        now_ms_item = utc_now_ms()
        now_iso = utc_now_iso()
        with db_session() as conn:
            row = conn.execute(
                """
                SELECT i.*, c.name AS customer_name, c.contact_name, c.contact_email, c.test_email
                FROM invoices i
                JOIN customers c ON c.id = i.customer_id
                WHERE i.id = ?
                  AND i.status IN ('chasing', 'promised')
                  AND i.next_action_at IS NOT NULL
                  AND i.next_action_at <= ?
                """,
                (inv_id, now_ms_item),
            ).fetchone()
            if not row:
                continue
            inv = dict(row)

            if inv["status"] == "chasing":
                current_step = int(inv["current_step"])
                if current_step < max_step:
                    if smtp_circuit.is_open:
                        continue
                    if _send_playbook_step(conn, inv, playbook, current_step + 1):
                        emails_sent += 1
                else:
                    conn.execute(
                        """
                        UPDATE invoices
                        SET status = 'needs_attention',
                            attention_reason = 'no_reply',
                            next_action_at = NULL,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now_iso, inv_id),
                    )
                    log_activity(
                        conn,
                        invoice_id=inv_id,
                        actor="agent",
                        event_type="escalated",
                        from_status="chasing",
                        to_status="needs_attention",
                        reason=f"Playbook completed ({max_step} emails sent) with no actionable reply",
                        metadata={"attention_reason": "no_reply"},
                    )
                    escalated += 1

            elif inv["status"] == "promised":
                conn.execute(
                    """
                    UPDATE invoices
                    SET status = 'needs_attention',
                        attention_reason = 'promise_date_passed',
                        next_action_at = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now_iso, inv_id),
                )
                log_activity(
                    conn,
                    invoice_id=inv_id,
                    actor="agent",
                    event_type="escalated",
                    from_status="promised",
                    to_status="needs_attention",
                    reason=f"Promised payment date ({inv.get('promised_date') or 'unspecified'}) passed without payment confirmation",
                    metadata={
                        "attention_reason": "promise_date_passed",
                        "promised_date": inv.get("promised_date"),
                        "promised_amount": inv.get("promised_amount"),
                    },
                )
                escalated += 1

    if emails_sent or escalated:
        broadcaster.publish(
            "update",
            {"source": "scheduler_tick", "emails_sent": emails_sent, "escalated": escalated},
        )
    return {"emails_sent": emails_sent, "escalated": escalated}


def apply_extracted_action(
    conn: sqlite3.Connection,
    *,
    invoice_id: int,
    action: ExtractedInvoiceAction,
    message_db_id: int,
    similar_precedents: list[dict[str, Any]] | None = None,
    force_execute: bool = False,
) -> str:
    """
    Applies a validated ExtractedInvoiceAction to an invoice inside the active transaction.
    If confidence < threshold (or overlapping & not force_execute), pauses chasing and
    routes to Needs Attention ('needs_review') with the agent's suggestion + precedents.
    """
    row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if not row:
        return "not_found"
    inv = dict(row)
    prev_status = inv["status"]
    now_iso = utc_now_iso()

    # Do not mutate already closed/paid invoices automatically — log for visibility
    if prev_status in ("paid", "closed") and not force_execute:
        log_activity(
            conn,
            invoice_id=invoice_id,
            actor="agent",
            event_type="reply_ignored_terminal",
            from_status=prev_status,
            to_status=prev_status,
            reason=f"Received reply on already {prev_status} invoice: {action.summary}",
            metadata=action.model_dump(),
        )
        return prev_status

    needs_human_review = (
        not force_execute
        and (action.confidence < settings.confidence_threshold or action.is_overlapping)
    )

    if needs_human_review:
        review_payload = {
            "suggested_action": action.model_dump(),
            "message_id": message_db_id,
            "similar_precedents": similar_precedents or [],
            "flagged_reason": (
                "Overlapping/mixed signals detected in reply"
                if action.is_overlapping
                else f"Low confidence ({action.confidence:.0%} < {settings.confidence_threshold:.0%})"
            ),
        }
        conn.execute(
            """
            UPDATE invoices
            SET status = 'needs_attention',
                attention_reason = 'needs_review',
                next_action_at = NULL,
                pending_review_json = ?,
                last_reply_summary = ?,
                last_reply_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (json.dumps(review_payload), action.summary, now_iso, now_iso, invoice_id),
        )
        if action.is_overlapping:
            _add_tag(conn, invoice_id, "overlapping_reply")
        log_activity(
            conn,
            invoice_id=invoice_id,
            actor="agent",
            event_type="flagged_for_review",
            from_status=prev_status,
            to_status="needs_attention",
            reason=f"Paused for human review ({review_payload['flagged_reason']}). Suggested: {action.intent} — {action.reason}",
            metadata=review_payload,
        )
        return "needs_attention"

    # Execute high-confidence (or human-approved) transition
    if action.intent == "promise_to_pay":
        wake_ms = _compute_promise_wake_ms(action.promised_date)
        promised_amt = action.promised_amount or inv["amount_inr"]
        conn.execute(
            """
            UPDATE invoices
            SET status = 'promised',
                attention_reason = NULL,
                next_action_at = ?,
                promised_date = ?,
                promised_amount = ?,
                pending_review_json = NULL,
                last_reply_summary = ?,
                last_reply_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                wake_ms,
                action.promised_date,
                promised_amt,
                action.summary,
                now_iso,
                now_iso,
                invoice_id,
            ),
        )
        log_activity(
            conn,
            invoice_id=invoice_id,
            actor="agent",
            event_type="promise_recorded",
            from_status=prev_status,
            to_status="promised",
            reason=f"Customer promised Rs {promised_amt:,} by {action.promised_date or 'TBD'} — stopped chasing. ({action.reason})",
            metadata=action.model_dump(),
        )
        return "promised"

    if action.intent == "dispute":
        reason_text = action.dispute_reason or action.summary
        conn.execute(
            """
            UPDATE invoices
            SET status = 'needs_attention',
                attention_reason = 'dispute',
                next_action_at = NULL,
                dispute_reason = ?,
                pending_review_json = NULL,
                last_reply_summary = ?,
                last_reply_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (reason_text, action.summary, now_iso, now_iso, invoice_id),
        )
        log_activity(
            conn,
            invoice_id=invoice_id,
            actor="agent",
            event_type="dispute_recorded",
            from_status=prev_status,
            to_status="needs_attention",
            reason=f"Customer disputed invoice: {reason_text} — stopped chasing and escalated.",
            metadata=action.model_dump(),
        )
        return "needs_attention"

    if action.intent == "says_paid":
        new_claim_count = int(inv.get("paid_claim_count") or 0) + 1
        claimed_amt = action.claimed_paid_amount or inv["amount_inr"]
        conn.execute(
            """
            UPDATE invoices
            SET status = 'needs_attention',
                attention_reason = 'says_paid',
                next_action_at = NULL,
                claimed_paid_amount = ?,
                claimed_paid_utr = COALESCE(?, claimed_paid_utr),
                paid_claim_count = ?,
                promised_date = COALESCE(?, promised_date),
                promised_amount = COALESCE(?, promised_amount),
                pending_review_json = NULL,
                last_reply_summary = ?,
                last_reply_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                claimed_amt,
                action.utr_or_ref,
                new_claim_count,
                action.promised_date,
                action.promised_amount,
                action.summary,
                now_iso,
                now_iso,
                invoice_id,
            ),
        )
        if new_claim_count >= 2:
            _add_tag(conn, invoice_id, f"repeat_paid_claim_x{new_claim_count}")
            _add_tag(conn, invoice_id, "repeat_paid_claim")
        utr_part = f" (UTR: {action.utr_or_ref})" if action.utr_or_ref else ""
        repeat_part = f" [Repeat claim ×{new_claim_count}]" if new_claim_count >= 2 else ""
        log_activity(
            conn,
            invoice_id=invoice_id,
            actor="agent",
            event_type="payment_claimed",
            from_status=prev_status,
            to_status="needs_attention",
            reason=f"Customer says paid Rs {claimed_amt:,}{utr_part}{repeat_part} — stopped chasing for human confirmation.",
            metadata=action.model_dump(),
        )
        return "needs_attention"

    # intent == "other": log and DO NOT stop chasing
    if action.other_category:
        _add_tag(conn, invoice_id, action.other_category)
    conn.execute(
        """
        UPDATE invoices
        SET last_reply_summary = ?,
            last_reply_at = ?,
            pending_review_json = NULL,
            updated_at = ?
        WHERE id = ?
        """,
        (action.summary, now_iso, now_iso, invoice_id),
    )
    log_activity(
        conn,
        invoice_id=invoice_id,
        actor="agent",
        event_type="reply_other_logged",
        from_status=prev_status,
        to_status=prev_status,
        reason=f"Logged non-stopping reply ({action.other_category or 'other'}): {action.summary} — continuing playbook.",
        metadata=action.model_dump(),
    )
    return prev_status


def apply_human_action(
    invoice_id: int,
    req: HumanActionRequest,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Applies a human workspace decision transactionally with optional Idempotency-Key dedupe."""
    now_iso = utc_now_iso()
    key = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None

    with db_session() as conn:
        if key:
            existing = conn.execute(
                "SELECT response_json FROM idempotency_keys WHERE key = ?", (key,)
            ).fetchone()
            if existing:
                cached = parse_json_col(existing["response_json"], {})
                logger.info(
                    "[IDEMPOTENCY] Replayed cached response for key=%s invoice_id=%s",
                    key,
                    invoice_id,
                )
                return {**cached, "reschedule": False, "idempotent_replay": True}

        result = _apply_human_action_tx(conn, invoice_id, req)
        if key:
            conn.execute(
                "INSERT INTO idempotency_keys (key, response_json, created_at) VALUES (?, ?, ?)",
                (key, json.dumps(result), now_iso),
            )
        return result


def _apply_human_action_tx(
    conn: sqlite3.Connection,
    invoice_id: int,
    req: HumanActionRequest,
) -> dict[str, Any]:
    """Inner transactional body for apply_human_action."""
    now_iso = utc_now_iso()
    now_ms = utc_now_ms()
    if True:
        row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        if not row:
            raise KeyError(f"Invoice {invoice_id} not found")
        inv = dict(row)
        prev_status = inv["status"]
        note_suffix = f" Note: {req.note}" if req.note else ""

        if req.action == "confirm_paid":
            conn.execute(
                """
                UPDATE invoices
                SET status = 'paid',
                    paid_amount = amount_inr,
                    attention_reason = NULL,
                    next_action_at = NULL,
                    pending_review_json = NULL,
                    closed_note = COALESCE(?, closed_note),
                    updated_at = ?
                WHERE id = ?
                """,
                (req.note, now_iso, invoice_id),
            )
            log_activity(
                conn,
                invoice_id=invoice_id,
                actor="human",
                event_type="payment_confirmed",
                from_status=prev_status,
                to_status="paid",
                reason=f"Human confirmed full payment received.{note_suffix}",
                metadata={"note": req.note},
            )
            return {"status": "paid", "reschedule": True}

        if req.action == "confirm_partial_paid":
            confirmed = req.confirmed_amount or inv.get("claimed_paid_amount") or 0
            if confirmed <= 0:
                raise ValueError("confirmed_amount must be greater than 0")
            prev_paid = int(inv.get("paid_amount") or 0)
            total_amt = int(inv["amount_inr"])
            new_paid = min(total_amt, prev_paid + int(confirmed))
            remaining = max(0, total_amt - new_paid)

            if remaining == 0:
                conn.execute(
                    """
                    UPDATE invoices
                    SET status = 'paid',
                        paid_amount = ?,
                        attention_reason = NULL,
                        next_action_at = NULL,
                        pending_review_json = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (new_paid, now_iso, invoice_id),
                )
                log_activity(
                    conn,
                    invoice_id=invoice_id,
                    actor="human",
                    event_type="payment_confirmed",
                    from_status=prev_status,
                    to_status="paid",
                    reason=f"Human confirmed Rs {confirmed:,} (total paid Rs {new_paid:,}) — invoice fully settled.{note_suffix}",
                    metadata={"confirmed_amount": confirmed, "paid_amount": new_paid, "remaining": 0},
                )
                return {"status": "paid", "reschedule": True}

            _add_tag(conn, invoice_id, "partially_paid")
            promised_date = req.promised_date or inv.get("promised_date")
            if promised_date:
                wake_ms = _compute_promise_wake_ms(promised_date)
                conn.execute(
                    """
                    UPDATE invoices
                    SET status = 'promised',
                        paid_amount = ?,
                        attention_reason = NULL,
                        promised_date = ?,
                        promised_amount = ?,
                        next_action_at = ?,
                        pending_review_json = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (new_paid, promised_date, remaining, wake_ms, now_iso, invoice_id),
                )
                log_activity(
                    conn,
                    invoice_id=invoice_id,
                    actor="human",
                    event_type="partial_payment_confirmed",
                    from_status=prev_status,
                    to_status="promised",
                    reason=f"Human confirmed partial payment of Rs {confirmed:,}. Remaining Rs {remaining:,} tracked as promised until {promised_date}.{note_suffix}",
                    metadata={
                        "confirmed_amount": confirmed,
                        "paid_amount": new_paid,
                        "remaining": remaining,
                        "promised_date": promised_date,
                    },
                )
                return {"status": "promised", "reschedule": True}

            new_cycle = int(inv["chase_cycle"]) + 1
            conn.execute(
                """
                UPDATE invoices
                SET status = 'chasing',
                    paid_amount = ?,
                    attention_reason = NULL,
                    chase_cycle = ?,
                    current_step = 0,
                    next_action_at = ?,
                    pending_review_json = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (new_paid, new_cycle, now_ms, now_iso, invoice_id),
            )
            log_activity(
                conn,
                invoice_id=invoice_id,
                actor="human",
                event_type="partial_payment_confirmed",
                from_status=prev_status,
                to_status="chasing",
                reason=f"Human confirmed partial payment of Rs {confirmed:,}. Resuming chasing (cycle {new_cycle}) for remaining Rs {remaining:,}.{note_suffix}",
                metadata={
                    "confirmed_amount": confirmed,
                    "paid_amount": new_paid,
                    "remaining": remaining,
                    "chase_cycle": new_cycle,
                },
            )
            return {"status": "chasing", "reschedule": True}

        if req.action in ("not_received", "resolve_dispute", "resume_chasing"):
            new_cycle = int(inv["chase_cycle"]) + 1
            conn.execute(
                """
                UPDATE invoices
                SET status = 'chasing',
                    attention_reason = NULL,
                    chase_cycle = ?,
                    current_step = 0,
                    next_action_at = ?,
                    pending_review_json = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (new_cycle, now_ms, now_iso, invoice_id),
            )
            if req.action == "not_received":
                _add_tag(conn, invoice_id, "previously_not_received")
                reason = f"Human marked payment NOT received — resuming chasing (cycle {new_cycle}).{note_suffix}"
            elif req.action == "resolve_dispute":
                reason = f"Human marked dispute resolved — resuming chasing (cycle {new_cycle}).{note_suffix}"
            else:
                reason = f"Human resumed chasing (cycle {new_cycle}).{note_suffix}"

            log_activity(
                conn,
                invoice_id=invoice_id,
                actor="human",
                event_type=req.action,
                from_status=prev_status,
                to_status="chasing",
                reason=reason,
                metadata={"chase_cycle": new_cycle, "note": req.note},
            )
            return {"status": "chasing", "reschedule": True}

        if req.action == "close":
            conn.execute(
                """
                UPDATE invoices
                SET status = 'closed',
                    attention_reason = NULL,
                    next_action_at = NULL,
                    pending_review_json = NULL,
                    closed_note = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (req.note or "Closed by human", now_iso, invoice_id),
            )
            log_activity(
                conn,
                invoice_id=invoice_id,
                actor="human",
                event_type="invoice_closed",
                from_status=prev_status,
                to_status="closed",
                reason=f"Human closed invoice.{note_suffix}",
                metadata={"note": req.note},
            )
            return {"status": "closed", "reschedule": True}

        if req.action == "approve_review":
            pending = parse_json_col(inv.get("pending_review_json"), {})
            suggested = pending.get("suggested_action")
            if not suggested:
                raise ValueError("No pending review suggestion found for this invoice")
            action_obj = ExtractedInvoiceAction.model_validate(suggested)

            # Save human precedent so future overlapping replies learn from this decision
            msg_row = conn.execute(
                "SELECT body FROM messages WHERE id = ?", (pending.get("message_id"),)
            ).fetchone()
            _save_human_precedent(
                conn,
                invoice_id=invoice_id,
                reply_text=msg_row["body"] if msg_row else (inv.get("last_reply_summary") or ""),
                agent_suggestion=suggested,
                chosen_intent=action_obj.intent,
                human_reason=req.note or f"Approved agent suggestion ({action_obj.intent})",
            )

            # If approved as 'other', resume chasing on a fresh/continued step
            if action_obj.intent == "other":
                new_cycle = max(1, int(inv["chase_cycle"]))
                conn.execute(
                    """
                    UPDATE invoices
                    SET status = 'chasing',
                        attention_reason = NULL,
                        chase_cycle = ?,
                        next_action_at = ?,
                        pending_review_json = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (new_cycle, now_ms + settings.ms_per_day, now_iso, invoice_id),
                )
                log_activity(
                    conn,
                    invoice_id=invoice_id,
                    actor="human",
                    event_type="review_approved",
                    from_status=prev_status,
                    to_status="chasing",
                    reason=f"Human approved 'other' classification — continuing playbook.{note_suffix}",
                    metadata={"approved_action": suggested},
                )
                return {"status": "chasing", "reschedule": True}

            new_status = apply_extracted_action(
                conn,
                invoice_id=invoice_id,
                action=action_obj,
                message_db_id=int(pending.get("message_id") or 0),
                force_execute=True,
            )
            log_activity(
                conn,
                invoice_id=invoice_id,
                actor="human",
                event_type="review_approved",
                from_status=prev_status,
                to_status=new_status,
                reason=f"Human approved agent suggestion ({action_obj.intent}).{note_suffix}",
                metadata={"approved_action": suggested},
            )
            return {"status": new_status, "reschedule": True}

        if req.action == "override_review":
            if not req.override_intent:
                raise ValueError("override_intent is required for override_review")
            pending = parse_json_col(inv.get("pending_review_json"), {})
            suggested = pending.get("suggested_action") or {}
            msg_row = conn.execute(
                "SELECT body FROM messages WHERE id = ?", (pending.get("message_id"),)
            ).fetchone()
            _save_human_precedent(
                conn,
                invoice_id=invoice_id,
                reply_text=msg_row["body"] if msg_row else (inv.get("last_reply_summary") or ""),
                agent_suggestion=suggested,
                chosen_intent=req.override_intent,
                human_reason=req.note or f"Human overrode to {req.override_intent}",
            )

            override_action = ExtractedInvoiceAction(
                invoice_no=inv["invoice_no"],
                intent=req.override_intent,
                confidence=1.0,
                is_overlapping=False,
                promised_date=req.promised_date or suggested.get("promised_date"),
                promised_amount=req.promised_amount or suggested.get("promised_amount"),
                claimed_paid_amount=suggested.get("claimed_paid_amount"),
                utr_or_ref=suggested.get("utr_or_ref"),
                dispute_reason=req.dispute_reason or suggested.get("dispute_reason") or req.note,
                other_category=suggested.get("other_category"),
                summary=suggested.get("summary") or (inv.get("last_reply_summary") or "Human override"),
                reason=req.note or f"Human overrode classification to {req.override_intent}",
            )

            if req.override_intent == "other":
                new_cycle = max(1, int(inv["chase_cycle"]))
                conn.execute(
                    """
                    UPDATE invoices
                    SET status = 'chasing',
                        attention_reason = NULL,
                        chase_cycle = ?,
                        next_action_at = ?,
                        pending_review_json = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (new_cycle, now_ms + settings.ms_per_day, now_iso, invoice_id),
                )
                log_activity(
                    conn,
                    invoice_id=invoice_id,
                    actor="human",
                    event_type="review_overridden",
                    from_status=prev_status,
                    to_status="chasing",
                    reason=f"Human overrode review to 'other' — continuing playbook.{note_suffix}",
                    metadata={"override_intent": "other", "note": req.note},
                )
                return {"status": "chasing", "reschedule": True}

            new_status = apply_extracted_action(
                conn,
                invoice_id=invoice_id,
                action=override_action,
                message_db_id=int(pending.get("message_id") or 0),
                force_execute=True,
            )
            log_activity(
                conn,
                invoice_id=invoice_id,
                actor="human",
                event_type="review_overridden",
                from_status=prev_status,
                to_status=new_status,
                reason=f"Human overrode review to {req.override_intent}.{note_suffix}",
                metadata={"override_intent": req.override_intent, "note": req.note},
            )
            return {"status": new_status, "reschedule": True}

        raise ValueError(f"Unsupported action: {req.action}")


def _save_human_precedent(
    conn: sqlite3.Connection,
    *,
    invoice_id: int,
    reply_text: str,
    agent_suggestion: dict[str, Any],
    chosen_intent: str,
    human_reason: str,
) -> None:
    if not reply_text.strip():
        return
    # Lazy import to avoid circular dependency with classifier
    from .classifier import compute_embedding_safe

    embedding = compute_embedding_safe(reply_text)
    conn.execute(
        """
        INSERT INTO human_precedents (
            invoice_id, reply_text, agent_suggestion_json, chosen_intent,
            human_reason, embedding_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            invoice_id,
            reply_text,
            json.dumps(agent_suggestion),
            chosen_intent,
            human_reason,
            json.dumps(embedding) if embedding else None,
            utc_now_iso(),
        ),
    )


class SingleAlarmScheduler:
    """
    Durable single-alarm scheduler backed by SQLite's MIN(next_action_at).
    Zero blind polling: sleeps until the single earliest due timestamp,
    and wakes immediately whenever reschedule() is signaled.
    """

    def __init__(self) -> None:
        self._wake_event: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self._stop = False
        self._next_wake_at: int | None = None

    @property
    def next_wake_at(self) -> int | None:
        return self._next_wake_at

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop = False
            self._wake_event = asyncio.Event()
            self._task = asyncio.create_task(self._loop(), name="single-alarm-scheduler")

    async def stop(self) -> None:
        self._stop = True
        if self._wake_event is not None:
            self._wake_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self._wake_event = None

    def reschedule(self) -> None:
        """Signals the alarm loop to immediately re-read MIN(next_action_at) from SQLite."""
        if self._wake_event is not None:
            self._wake_event.set()

    def _get_earliest_wake_at(self) -> int | None:
        with db_session() as conn:
            row = conn.execute(
                """
                SELECT MIN(next_action_at) AS earliest
                FROM invoices
                WHERE status IN ('chasing', 'promised')
                  AND next_action_at IS NOT NULL
                """
            ).fetchone()
            return int(row["earliest"]) if row and row["earliest"] is not None else None

    async def _loop(self) -> None:
        logger.info("[SCHEDULER] SingleAlarmScheduler started")
        while not self._stop:
            try:
                # 1. Process anything currently due (catches missed deadlines after restarts)
                res = await asyncio.to_thread(process_due_invoices_sync)
                if res["emails_sent"] or res["escalated"]:
                    logger.info(
                        "[SCHEDULER] Tick processed | emails_sent=%d | escalated=%d",
                        res["emails_sent"],
                        res["escalated"],
                    )

                # 2. Query single earliest future deadline
                earliest = await asyncio.to_thread(self._get_earliest_wake_at)
                self._next_wake_at = earliest
                self._wake_event.clear()

                if earliest is None:
                    logger.info("[SCHEDULER] Idle (no upcoming deadlines) — waiting for reschedule()")
                    await self._wake_event.wait()
                else:
                    delay_sec = max(0.0, (earliest - utc_now_ms()) / 1000.0)
                    if delay_sec == 0.0 and not (res["emails_sent"] or res["escalated"]):
                        delay_sec = 2.0
                    logger.info(
                        "[SCHEDULER] Armed single alarm | next_wake_in=%.1fs",
                        delay_sec,
                    )
                    try:
                        await asyncio.wait_for(self._wake_event.wait(), timeout=delay_sec)
                    except asyncio.TimeoutError:
                        pass
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("[SCHEDULER] Error in SingleAlarmScheduler loop")
                await asyncio.sleep(2.0)


scheduler = SingleAlarmScheduler()
