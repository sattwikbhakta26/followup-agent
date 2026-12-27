from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from .config import settings
from .db import db_session, log_activity, parse_json_col, utc_now_iso
from .engine import apply_extracted_action, scheduler
from .events import broadcaster
from .models import (
    ExtractedInvoiceAction,
    InboundEmailPayload,
    ReplyExtractionResult,
)

logger = logging.getLogger(__name__)

INVOICE_NO_RE = re.compile(r"\bINV-\d+\b", re.IGNORECASE)


def _get_genai_client():
    if not settings.gemini_api_key.strip():
        return None
    from google import genai
    from google.genai import types

    return genai.Client(
        api_key=settings.gemini_api_key.strip(),
        http_options=types.HttpOptions(timeout=30_000),
    )


def compute_embedding_safe(text: str) -> list[float] | None:
    """Computes a Gemini text embedding if API key is configured; returns None otherwise."""
    client = _get_genai_client()
    if not client or not text.strip():
        return None
    try:
        res = client.models.embed_content(
            model=settings.gemini_embedding_model,
            contents=text[:2000],
        )
        if res.embeddings and res.embeddings[0].values:
            return list(res.embeddings[0].values)
    except Exception:
        logger.warning("Failed to compute Gemini embedding; falling back to keyword similarity")
    return None


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def _token_jaccard(text_a: str, text_b: str) -> float:
    toks_a = set(re.findall(r"[a-z0-9]+", text_a.lower()))
    toks_b = set(re.findall(r"[a-z0-9]+", text_b.lower()))
    if not toks_a or not toks_b:
        return 0.0
    return len(toks_a & toks_b) / len(toks_a | toks_b)


def find_similar_precedents(
    conn: sqlite3.Connection,
    reply_text: str,
    top_k: int = 3,
) -> list[dict[str, Any]]:
    """
    Pass-2 lookup: finds top-K similar past human-verified resolutions from human_precedents.
    Uses Gemini embeddings + cosine similarity when available, falling back to Jaccard token overlap.
    """
    rows = conn.execute(
        """
        SELECT id, invoice_id, reply_text, chosen_intent, human_reason, embedding_json, created_at
        FROM human_precedents
        ORDER BY id DESC
        LIMIT 500
        """
    ).fetchall()
    if not rows:
        return []

    query_emb = compute_embedding_safe(reply_text)
    scored: list[tuple[float, dict[str, Any]]] = []
    for r in rows:
        emb = parse_json_col(r["embedding_json"], None)
        if query_emb and emb:
            score = _cosine_similarity(query_emb, emb)
        else:
            score = _token_jaccard(reply_text, r["reply_text"])
        if score > 0.15:
            scored.append(
                (
                    score,
                    {
                        "id": int(r["id"]),
                        "reply_text": r["reply_text"],
                        "chosen_intent": r["chosen_intent"],
                        "human_reason": r["human_reason"],
                        "similarity": round(score, 3),
                        "created_at": r["created_at"],
                    },
                )
            )
    scored.sort(key=lambda x: x[0], reverse=True)
    return [item for _, item in scored[:top_k]]


def _match_customer_and_thread(
    conn: sqlite3.Connection,
    payload: InboundEmailPayload,
) -> tuple[dict[str, Any] | None, list[str], str]:
    """
    Deterministically identifies the customer and any explicitly linked invoice_no(s)
    before calling the LLM, in priority order:
    1. Explicit UI simulation hint (customer_name / invoice_no)
    2. In-Reply-To / References header match against outbound messages
    3. Invoice numbers mentioned in Subject or Body
    4. Sender email match (contact_email or test_email)
    """
    mentioned_invs = list(
        dict.fromkeys(
            m.upper()
            for m in INVOICE_NO_RE.findall(f"{payload.subject}\n{payload.body}")
        )
    )
    if payload.invoice_no and payload.invoice_no.upper() not in mentioned_invs:
        mentioned_invs.insert(0, payload.invoice_no.upper())

    # 1. Explicit simulation hint
    if payload.customer_name:
        row = conn.execute(
            "SELECT * FROM customers WHERE LOWER(name) = LOWER(?)",
            (payload.customer_name.strip(),),
        ).fetchone()
        if row:
            return dict(row), mentioned_invs, f"matched via customer hint ({row['name']})"

    # 2. Thread header match (In-Reply-To / References)
    ref_ids: list[str] = []
    if payload.in_reply_to:
        ref_ids.append(payload.in_reply_to.strip())
    if payload.references:
        ref_ids.extend(tok.strip() for tok in payload.references.split() if tok.strip())

    for mid in ref_ids:
        msg_row = conn.execute(
            "SELECT id, customer_id FROM messages WHERE message_id = ?", (mid,)
        ).fetchone()
        if msg_row and msg_row["customer_id"]:
            cust = conn.execute(
                "SELECT * FROM customers WHERE id = ?", (msg_row["customer_id"],)
            ).fetchone()
            inv_rows = conn.execute(
                """
                SELECT i.invoice_no FROM invoices i
                JOIN invoice_messages im ON im.invoice_id = i.id
                WHERE im.message_id = ?
                """,
                (msg_row["id"],),
            ).fetchall()
            for ir in inv_rows:
                if ir["invoice_no"] not in mentioned_invs:
                    mentioned_invs.append(ir["invoice_no"])
            if cust:
                return dict(cust), mentioned_invs, f"matched via email thread header ({mid})"

    # 3. Invoice number in subject/body
    for inv_no in mentioned_invs:
        row = conn.execute(
            """
            SELECT c.* FROM customers c
            JOIN invoices i ON i.customer_id = c.id
            WHERE UPPER(i.invoice_no) = UPPER(?)
            """,
            (inv_no,),
        ).fetchone()
        if row:
            return dict(row), mentioned_invs, f"matched via mentioned invoice {inv_no}"

    # 4. Sender email match
    sender = payload.from_email.strip().lower()
    if sender:
        row = conn.execute(
            """
            SELECT * FROM customers
            WHERE LOWER(contact_email) = ? OR LOWER(COALESCE(test_email, '')) = ?
            """,
            (sender, sender),
        ).fetchone()
        if row:
            return dict(row), mentioned_invs, f"matched via sender email ({sender})"

    return None, mentioned_invs, "could not match customer"


def _build_llm_prompt(
    *,
    customer: dict[str, Any],
    open_invoices: list[dict[str, Any]],
    recent_messages: list[dict[str, Any]],
    mentioned_invs: list[str],
    payload: InboundEmailPayload,
    today_iso: str,
    precedents: list[dict[str, Any]] | None = None,
    tier1_draft: ReplyExtractionResult | None = None,
) -> str:
    inv_lines = []
    for inv in open_invoices:
        extra = []
        if inv.get("promised_date"):
            extra.append(f"existing_promise={inv['promised_date']} (Rs {inv.get('promised_amount')})")
        if inv.get("dispute_reason"):
            extra.append(f"existing_dispute={inv['dispute_reason']}")
        extra_str = f" | {', '.join(extra)}" if extra else ""
        inv_lines.append(
            f"- {inv['invoice_no']}: amount_inr={inv['amount_inr']}, due_date={inv['due_date']}, status={inv['status']}{extra_str}"
        )

    hist_lines = []
    for m in recent_messages[:8]:
        inv_tag = f" [Invoices: {m['invoice_nos']}]" if m.get("invoice_nos") else ""
        hist_lines.append(
            f"- [{m['direction'].upper()} {m['created_at'][:10]}]{inv_tag} Subject: {m['subject']} | Body: {m['body'][:240]}"
        )

    precedent_block = ""
    if precedents:
        p_lines = [
            f"- Past reply: \"{p['reply_text'][:180]}\" -> Human chose `{p['chosen_intent']}` (reason: {p['human_reason']}, similarity={p['similarity']})"
            for p in precedents
        ]
        precedent_block = (
            "\nSIMILAR PAST HUMAN DECISIONS (use as team policy precedents, never override current customer facts):\n"
            + "\n".join(p_lines)
            + "\n"
        )

    tier1_block = ""
    if tier1_draft:
        tier1_block = (
            "\nTIER-1 FAST MODEL DRAFT (flagged as uncertain/overlapping — verify carefully, check arithmetic across multiple invoices, and resolve ambiguity if clear; keep is_overlapping=true or confidence < 0.75 if a human truly should decide):\n"
            + tier1_draft.model_dump_json()
            + "\n"
        )

    return f"""You are an Accounts Receivable invoice reply analyzer.
Today's date (UTC): {today_iso}

Customer: {customer['name']} (Contact: {customer['contact_name']})
Explicitly referenced/thread invoice(s): {', '.join(mentioned_invs) if mentioned_invs else 'None'}

Customer's invoices:
{chr(10).join(inv_lines) if inv_lines else '- None'}

Recent email history for this customer:
{chr(10).join(hist_lines) if hist_lines else '- None'}
{precedent_block}{tier1_block}
NEW INBOUND EMAIL:
From: {payload.from_email}
Subject: {payload.subject}
Body:
{payload.body}

INSTRUCTIONS:
1. Identify WHICH invoice(s) from the customer's list this email applies to.
   - One email may apply to MULTIPLE invoices (e.g., "all three invoices", or an amount equal to the sum of two invoices).
   - Resolve cross-references like "along with the other one" using the customer's existing promises / recent messages.
   - Only emit invoice_no values that exist in the customer's invoice list above.
2. For EACH affected invoice, classify `intent` into exactly one of:
   - `promise_to_pay`: customer commits to paying on a future date/timeframe (resolve relative dates like "kal tak", "this Friday", "31st", "next week", "end of January" relative to today {today_iso}).
   - `dispute`: customer challenges the invoice (damaged goods, PO rate mismatch, short shipment, temperature excursion, missing GRN, pending credit note, freight dispute).
   - `says_paid`: customer claims payment was already made (including NEFT/UTR, partial payment made today, TDS deducted + balance paid, settled against advance).
   - `other`: OOO, auto-reply, "Noted", "Ok", forwarding internally, asking to resend invoice, new AP email, unsubscribe/wrong recipient, asking for extension without firm date, referring to phone contact.
3. Set `is_overlapping = true` if the reply mixes TWO stopping intents for the SAME invoice (e.g., partial payment made today + balance promised later, or dispute + conditional promise, or TDS deduction + paid).
4. Set `confidence` honestly between 0.0 and 1.0:
   - High (0.85-0.98) when invoice match and intent are unambiguous.
   - Lower (< 0.75) when invoice match is guessed, date is vague/conditional, or intent is ambiguous.
5. Keep `summary` to one crisp sentence of what the customer said, and `reason` to a clear explanation of your classification.
"""


def _classify_with_gemini(prompt: str, model_name: str | None = None) -> ReplyExtractionResult | None:
    client = _get_genai_client()
    if not client:
        return None
    from typing import Literal
    from pydantic import BaseModel
    from google.genai import types

    # Gemini API response_schema forbids JSON Schema "default" keys,
    # so we pass a zero-default schema to Gemini and validate with ReplyExtractionResult.
    class _GeminiAction(BaseModel):
        invoice_no: str
        intent: Literal["promise_to_pay", "dispute", "says_paid", "other"]
        confidence: float
        is_overlapping: bool
        promised_date: str | None
        promised_amount: int | None
        claimed_paid_amount: int | None
        utr_or_ref: str | None
        dispute_reason: str | None
        other_category: Literal[
            "ooo",
            "auto_reply",
            "resend_invoice",
            "opt_out",
            "new_contact",
            "extension_request",
            "forwarded",
            "ack",
        ] | None
        summary: str
        reason: str

    class _GeminiExtraction(BaseModel):
        customer_match_note: str
        actions: list[_GeminiAction]

    last_exc: Exception | None = None
    target_model = model_name or settings.gemini_model
    models_to_try = [target_model]
    if target_model == settings.gemini_model and settings.gemini_complex_model.strip():
        models_to_try.append(settings.gemini_complex_model.strip())

    for idx, mdl in enumerate(models_to_try):
        for attempt in range(2):
            try:
                response = client.models.generate_content(
                    model=mdl,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=_GeminiExtraction,
                        temperature=0.1,
                    ),
                )
                if response.parsed is not None:
                    return ReplyExtractionResult.model_validate(response.parsed.model_dump())
                if response.text:
                    return ReplyExtractionResult.model_validate_json(response.text)
                return None
            except Exception as exc:
                last_exc = exc
                err_txt = str(exc)
                is_transient = any(code in err_txt for code in ("503", "429", "UNAVAILABLE", "RESOURCE_EXHAUSTED"))
                if is_transient and attempt == 0:
                    logger.warning("[GEMINI] Transient error on %s (%s) — retrying in 1.5s", mdl, err_txt[:100])
                    time.sleep(1.5)
                    continue
                if is_transient and idx + 1 < len(models_to_try):
                    logger.warning("[GEMINI] %s unavailable — falling back to %s", mdl, models_to_try[idx + 1])
                    break
                raise
    if last_exc:
        raise last_exc
    return None


def _heuristic_fallback_classify(
    *,
    open_invoices: list[dict[str, Any]],
    mentioned_invs: list[str],
    payload: InboundEmailPayload,
) -> ReplyExtractionResult:
    """
    Deterministic fallback used ONLY when GEMINI_API_KEY is not configured.
    Ensures the app remains testable end-to-end without an API key, with lower confidence
    on nuanced cases so human review still works cleanly.
    """
    text = f"{payload.subject}\n{payload.body}".lower()
    target_invs = [
        inv for inv in open_invoices if inv["invoice_no"].upper() in [m.upper() for m in mentioned_invs]
    ]
    if not target_invs and len(open_invoices) == 1:
        target_invs = open_invoices[:1]
    elif not target_invs and open_invoices:
        target_invs = open_invoices[:1]

    utr_match = re.search(r"\butr[:\s#-]*([a-z0-9]{8,})\b", payload.body, re.IGNORECASE)
    utr = utr_match.group(1) if utr_match else None

    is_dispute = any(
        k in text
        for k in [
            "damaged",
            "credit note",
            "does not match",
            "short shipment",
            "disputing",
            "never received",
            "holding payment",
            "revised invoice",
            "temperature",
        ]
    )
    is_paid = any(
        k in text
        for k in [
            "already paid",
            "payment done",
            "paid rs",
            "paid.",
            "was paid",
            "payment processed",
            "utr",
            "settled against",
            "released rs",
            "deducted tds",
        ]
    )
    is_promise = any(
        k in text
        for k in [
            "will pay",
            "will release",
            "will clear",
            "will be paid",
            "scheduled for",
            "paying this week",
            "kal tak",
            "payment run",
            "cheque will be signed",
            "balance will follow",
            "remaining by",
        ]
    )
    is_overlapping = sum([is_dispute, is_paid, is_promise]) >= 2

    if is_dispute:
        intent = "dispute"
        conf = 0.72 if is_overlapping else 0.85
    elif is_paid:
        intent = "says_paid"
        conf = 0.70 if is_overlapping else 0.88
    elif is_promise:
        intent = "promise_to_pay"
        conf = 0.80
    else:
        intent = "other"
        conf = 0.82

    other_cat = None
    if intent == "other":
        if "out of office" in text or "ooo" in text:
            other_cat = "ooo"
        elif "automated response" in text or "ticket number" in text:
            other_cat = "auto_reply"
        elif "resend" in text and "invoice" in text:
            other_cat = "resend_invoice"
        elif "unsubscribe" in text or "stop emailing" in text:
            other_cat = "opt_out"
        elif "new ap email" in text or "talk to mr" in text:
            other_cat = "new_contact"
        elif "more days" in text:
            other_cat = "extension_request"
        elif "forwarding" in text:
            other_cat = "forwarded"
        else:
            other_cat = "ack"

    actions = [
        ExtractedInvoiceAction(
            invoice_no=inv["invoice_no"],
            intent=intent,  # type: ignore[arg-type]
            confidence=conf,
            is_overlapping=is_overlapping,
            promised_date=None,
            promised_amount=inv["amount_inr"] if intent == "promise_to_pay" else None,
            claimed_paid_amount=inv["amount_inr"] if intent == "says_paid" else None,
            utr_or_ref=utr,
            dispute_reason=payload.body.strip()[:200] if intent == "dispute" else None,
            other_category=other_cat,  # type: ignore[arg-type]
            summary=payload.body.strip()[:160],
            reason="Classified via local fallback (set GEMINI_API_KEY for full Gemini Pydantic extraction)",
        )
        for inv in target_invs
    ]
    return ReplyExtractionResult(
        customer_match_note="heuristic fallback (GEMINI_API_KEY not configured)",
        actions=actions,
    )


def _merge_duplicate_invoice_actions(
    actions: list[ExtractedInvoiceAction],
    inv_by_no: dict[str, dict[str, Any]],
) -> list[tuple[dict[str, Any], ExtractedInvoiceAction]]:
    """
    Validates invoice_no against the customer's open invoices and merges multiple
    actions targeting the same invoice_no in one email into a single overlapping
    action (precedence: dispute > says_paid > promise_to_pay > other) so no
    extracted fields (e.g. claimed_paid_amount + promised_date) are lost.
    """
    precedence = {"dispute": 3, "says_paid": 2, "promise_to_pay": 1, "other": 0}
    grouped: dict[str, list[ExtractedInvoiceAction]] = {}
    order: list[str] = []
    for act in actions:
        key = act.invoice_no.upper()
        if key not in inv_by_no:
            continue
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append(act)

    merged: list[tuple[dict[str, Any], ExtractedInvoiceAction]] = []
    for key in order:
        inv = inv_by_no[key]
        group = grouped[key]
        if len(group) == 1:
            merged.append((inv, group[0]))
            continue
        group_sorted = sorted(group, key=lambda a: precedence.get(a.intent, 0), reverse=True)
        primary = group_sorted[0]
        combined = ExtractedInvoiceAction(
            invoice_no=inv["invoice_no"],
            intent=primary.intent,
            confidence=min(a.confidence for a in group),
            is_overlapping=True,
            promised_date=next((a.promised_date for a in group if a.promised_date), None),
            promised_amount=next((a.promised_amount for a in group if a.promised_amount is not None), None),
            claimed_paid_amount=next((a.claimed_paid_amount for a in group if a.claimed_paid_amount is not None), None),
            utr_or_ref=next((a.utr_or_ref for a in group if a.utr_or_ref), None),
            dispute_reason=next((a.dispute_reason for a in group if a.dispute_reason), None),
            other_category=next((a.other_category for a in group if a.other_category), None),
            summary=" ".join(dict.fromkeys(a.summary for a in group))[:240],
            reason=" | ".join(dict.fromkeys(f"[{a.intent}] {a.reason}" for a in group)),
        )
        merged.append((inv, combined))
    return merged


def process_inbound_email_sync(payload: InboundEmailPayload) -> dict[str, Any]:
    """
    End-to-end inbound email handler:
    1. Dedupes by message_id
    2. Matches customer + gathers all customer invoices & recent thread
    3. Runs Pass-1 Gemini Pydantic structured extraction (or fallback if no API key)
    4. Validates extracted invoice numbers against customer's actual invoices
    5. On low-confidence or overlapping replies, runs Pass-2 human precedent lookup
    6. Applies state transitions transactionally and triggers scheduler.reschedule()
    """
    msg_id = payload.message_id or f"<sim-{uuid.uuid4().hex}@inbound.local>"
    now_iso = utc_now_iso()
    logger.info(
        "[INBOUND] Received email | from=%s | subject=%r | msg_id=%s",
        payload.from_email,
        payload.subject,
        msg_id,
    )

    with db_session() as conn:
        # 1. Dedupe
        existing = conn.execute(
            "SELECT id FROM messages WHERE message_id = ?", (msg_id,)
        ).fetchone()
        if existing:
            logger.info("[INBOUND] Duplicate msg_id=%s — skipping", msg_id)
            return {"status": "duplicate", "message_db_id": int(existing["id"])}

        # 2. Match customer & context
        customer, mentioned_invs, match_note = _match_customer_and_thread(conn, payload)
        if not customer:
            logger.info("[MATCH] Unmatched email from=%s (%s)", payload.from_email, match_note)
            cur = conn.execute(
                """
                INSERT INTO messages (
                    customer_id, direction, message_id, in_reply_to, references_header,
                    from_email, to_email, subject, body, created_at
                ) VALUES (NULL, 'inbound', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg_id,
                    payload.in_reply_to,
                    payload.references,
                    payload.from_email,
                    payload.to_email or settings.gmail_user or "agent@local",
                    payload.subject,
                    payload.body,
                    now_iso,
                ),
            )
            log_activity(
                conn,
                invoice_id=None,
                actor="agent",
                event_type="reply_unmatched",
                reason=f"Received inbound email from {payload.from_email} ('{payload.subject}') but could not match to any customer or invoice.",
                metadata={"from_email": payload.from_email, "subject": payload.subject},
            )
            return {"status": "unmatched", "message_db_id": int(cur.lastrowid)}

        customer_id = int(customer["id"])
        logger.info(
            "[MATCH] Customer=%s | %s | mentioned_invoices=%s",
            customer["name"],
            match_note,
            mentioned_invs,
        )
        if mentioned_invs:
            placeholders = ",".join("?" for _ in mentioned_invs)
            inv_query = f"""
                SELECT * FROM invoices
                WHERE customer_id = ?
                  AND (status NOT IN ('paid', 'closed') OR UPPER(invoice_no) IN ({placeholders}))
                ORDER BY invoice_no ASC
            """
            inv_params: tuple[Any, ...] = (customer_id, *(m.upper() for m in mentioned_invs))
        else:
            inv_query = """
                SELECT * FROM invoices
                WHERE customer_id = ?
                  AND status NOT IN ('paid', 'closed')
                ORDER BY invoice_no ASC
            """
            inv_params = (customer_id,)

        open_invoices = [
            dict(r)
            for r in conn.execute(inv_query, inv_params).fetchall()
        ]
        recent_messages = [
            dict(r)
            for r in conn.execute(
                """
                SELECT m.direction, m.subject, m.body, m.created_at,
                       GROUP_CONCAT(i.invoice_no, ', ') AS invoice_nos
                FROM messages m
                LEFT JOIN invoice_messages im ON im.message_id = m.id
                LEFT JOIN invoices i ON i.id = im.invoice_id
                WHERE m.customer_id = ?
                GROUP BY m.id
                ORDER BY m.id DESC
                LIMIT 8
                """,
                (customer_id,),
            ).fetchall()
        ]

        # 3. Tier-1 (fast) LLM classification
        today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        prompt = _build_llm_prompt(
            customer=customer,
            open_invoices=open_invoices,
            recent_messages=recent_messages,
            mentioned_invs=mentioned_invs,
            payload=payload,
            today_iso=today_iso,
        )

        extraction: ReplyExtractionResult | None = None
        used_llm = False
        model_tier = "fallback"
        model_used = "heuristic"
        precedents: list[dict[str, Any]] = []

        try:
            t0 = time.perf_counter()
            logger.info("[TIER-1] Calling %s for %s...", settings.gemini_model, customer["name"])
            extraction = _classify_with_gemini(prompt, settings.gemini_model)
            if extraction is not None:
                used_llm = True
                model_tier = "tier1_fast"
                model_used = settings.gemini_model
                logger.info(
                    "[TIER-1] Done in %.2fs | actions=%d | intents=%s",
                    time.perf_counter() - t0,
                    len(extraction.actions),
                    [(a.invoice_no, a.intent, round(a.confidence, 2), a.is_overlapping) for a in extraction.actions],
                )
        except Exception as exc:
            logger.exception("[TIER-1] Gemini failed; falling back to heuristic")
            extraction = _heuristic_fallback_classify(
                open_invoices=open_invoices,
                mentioned_invs=mentioned_invs,
                payload=payload,
            )
            extraction.customer_match_note = f"Gemini error fallback ({exc})"

        if extraction is None:
            logger.info("[TIER-1] No GEMINI_API_KEY configured — using heuristic fallback")
            extraction = _heuristic_fallback_classify(
                open_invoices=open_invoices,
                mentioned_invs=mentioned_invs,
                payload=payload,
            )

        # Check if Tier-2 escalation is needed (low confidence, overlapping, or empty actions)
        inv_by_no = {inv["invoice_no"].upper(): inv for inv in open_invoices}
        tier1_valid = [
            a for a in extraction.actions if a.invoice_no.upper() in inv_by_no
        ]
        needs_tier2 = (
            not tier1_valid
            or any(
                a.confidence < settings.confidence_threshold or a.is_overlapping
                for a in tier1_valid
            )
        )

        if needs_tier2:
            # Retrieve similar past human decisions for Pass 2
            precedents = find_similar_precedents(conn, payload.body, top_k=3)
            logger.info(
                "[TIER-2] Escalating (uncertain/overlapping) | retrieved %d human precedent(s)",
                len(precedents),
            )
            if (
                used_llm
                and settings.gemini_complex_model.strip()
                and settings.gemini_complex_model.strip() != settings.gemini_model.strip()
            ):
                try:
                    t1 = time.perf_counter()
                    logger.info(
                        "[TIER-2] Calling %s for %s...",
                        settings.gemini_complex_model.strip(),
                        customer["name"],
                    )
                    tier2_prompt = _build_llm_prompt(
                        customer=customer,
                        open_invoices=open_invoices,
                        recent_messages=recent_messages,
                        mentioned_invs=mentioned_invs,
                        payload=payload,
                        today_iso=today_iso,
                        precedents=precedents,
                        tier1_draft=extraction,
                    )
                    tier2_res = _classify_with_gemini(
                        tier2_prompt, settings.gemini_complex_model.strip()
                    )
                    if tier2_res is not None:
                        extraction = tier2_res
                        model_tier = "tier2_complex"
                        model_used = settings.gemini_complex_model.strip()
                        logger.info(
                            "[TIER-2] Done in %.2fs | actions=%d | intents=%s",
                            time.perf_counter() - t1,
                            len(extraction.actions),
                            [(a.invoice_no, a.intent, round(a.confidence, 2), a.is_overlapping) for a in extraction.actions],
                        )
                except Exception:
                    logger.warning(
                        "[TIER-2] Complex model (%s) failed or timed out; keeping Tier-1 result",
                        settings.gemini_complex_model,
                    )

        # Store inbound message
        avg_conf = (
            sum(a.confidence for a in extraction.actions) / len(extraction.actions)
            if extraction.actions
            else 0.0
        )
        cur = conn.execute(
            """
            INSERT INTO messages (
                customer_id, direction, message_id, in_reply_to, references_header,
                from_email, to_email, subject, body, llm_output_json, confidence, created_at
            ) VALUES (?, 'inbound', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                customer_id,
                msg_id,
                payload.in_reply_to,
                payload.references,
                payload.from_email,
                payload.to_email or settings.gmail_user or "agent@local",
                payload.subject,
                payload.body,
                extraction.model_dump_json(),
                avg_conf,
                now_iso,
            ),
        )
        message_db_id = int(cur.lastrowid)

        # 4. Validate invoice numbers against customer's actual invoices
        #    and merge any duplicate invoice_no entries emitted for the same email
        valid_actions = _merge_duplicate_invoice_actions(extraction.actions, inv_by_no)

        if not valid_actions:
            log_activity(
                conn,
                invoice_id=None,
                actor="agent",
                event_type="reply_no_invoice_match",
                reason=f"Matched customer {customer['name']} ({match_note}), but {model_used} could not confidently match any invoice.",
                metadata={
                    "customer": customer["name"],
                    "subject": payload.subject,
                    "model_tier": model_tier,
                    "model_used": model_used,
                    "llm_output": extraction.model_dump(),
                },
            )
            return {
                "status": "no_invoice_match",
                "customer": customer["name"],
                "model_tier": model_tier,
                "model_used": model_used,
                "message_db_id": message_db_id,
            }

        # 5. Apply each validated action transactionally (Tier 3 human review if still uncertain/overlapping)
        applied: list[dict[str, Any]] = []
        for inv, act in valid_actions:
            inv_id = int(inv["id"])
            conn.execute(
                "INSERT OR IGNORE INTO invoice_messages (invoice_id, message_id) VALUES (?, ?)",
                (inv_id, message_db_id),
            )
            log_activity(
                conn,
                invoice_id=inv_id,
                actor="agent",
                event_type="reply_received",
                reason=f"Read reply from {customer['name']} via {model_used} ({match_note}): \"{act.summary}\"",
                metadata={
                    "message_id": message_db_id,
                    "intent": act.intent,
                    "confidence": act.confidence,
                    "is_overlapping": act.is_overlapping,
                    "used_llm": used_llm,
                    "model_tier": model_tier,
                    "model_used": model_used,
                },
            )
            new_status = apply_extracted_action(
                conn,
                invoice_id=inv_id,
                action=act,
                message_db_id=message_db_id,
                similar_precedents=precedents,
            )
            applied.append(
                {
                    "invoice_no": inv["invoice_no"],
                    "intent": act.intent,
                    "confidence": act.confidence,
                    "is_overlapping": act.is_overlapping,
                    "model_tier": model_tier,
                    "model_used": model_used,
                    "new_status": new_status,
                }
            )

    # Wake/re-arm the single-alarm scheduler outside the DB transaction
    scheduler.reschedule()
    broadcaster.publish(
        "update",
        {"source": "inbound_email", "customer": customer["name"], "applied": len(applied)},
    )

    return {
        "status": "processed",
        "customer": customer["name"],
        "match_note": match_note,
        "used_llm": used_llm,
        "model_tier": model_tier,
        "model_used": model_used,
        "message_db_id": message_db_id,
        "applied": applied,
    }
