from __future__ import annotations

import asyncio
import logging
import math
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

from .classifier import process_inbound_email_sync
from .config import ROOT_DIR, settings
from .db import db_session, init_db, parse_json_col
from .email_service import fetch_unseen_emails_sync, imap_client
from .engine import (
    apply_human_action,
    process_due_invoices_sync,
    scheduler,
    smtp_circuit,
    start_chasing_invoices,
)
from .events import broadcaster
from .models import (
    CustomerEmailOverrideRequest,
    HumanActionRequest,
    InboundEmailPayload,
    InvoiceQueryRequest,
    InvoiceSummary,
    PaginatedInvoicesResponse,
    SettingsUpdateRequest,
)
from .seed import load_playbook, resolve_customer_email, seed_from_csv

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

_imap_task: asyncio.Task[None] | None = None
_imap_stop = False


async def _imap_poll_loop() -> None:
    logger.info("IMAP poller loop started (interval=%ss)", settings.imap_poll_seconds)
    while not _imap_stop:
        try:
            if not settings.email_dry_run and settings.gmail_user and settings.gmail_app_password:
                inbound_list = await asyncio.to_thread(fetch_unseen_emails_sync)
                for item in inbound_list:
                    await asyncio.to_thread(process_inbound_email_sync, item)
        except asyncio.CancelledError:
            break
        except Exception:
            logger.exception("Error in IMAP poller loop")
        await asyncio.sleep(max(3, settings.imap_poll_seconds))


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _imap_task, _imap_stop
    broadcaster.bind_loop(asyncio.get_running_loop())
    init_db()
    seed_from_csv(force_reset=False)
    scheduler.start()
    _imap_stop = False
    _imap_task = asyncio.create_task(_imap_poll_loop(), name="imap-poller")
    try:
        yield
    finally:
        broadcaster.shutdown()
        _imap_stop = True
        if _imap_task:
            _imap_task.cancel()
            try:
                await _imap_task
            except asyncio.CancelledError:
                pass
        await scheduler.stop()
        imap_client.close()


app = FastAPI(
    title="Follow-Up Agent API",
    version="1.0.0",
    lifespan=lifespan,
)

origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins or ["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _row_to_invoice_summary(row: Any) -> InvoiceSummary:
    r = dict(row)
    effective = resolve_customer_email(r["contact_email"], r["test_email"], r["customer_name"])
    amount_inr = int(r["amount_inr"])
    paid_amount = int(r.get("paid_amount") or 0)
    return InvoiceSummary(
        id=int(r["id"]),
        invoice_no=r["invoice_no"],
        customer_id=int(r["customer_id"]),
        customer_name=r["customer_name"],
        contact_name=r["contact_name"],
        contact_email=r["contact_email"],
        effective_email=effective,
        invoice_date=r["invoice_date"],
        due_date=r["due_date"],
        amount_inr=amount_inr,
        status=r["status"],
        attention_reason=r["attention_reason"],
        chase_cycle=int(r["chase_cycle"]),
        current_step=int(r["current_step"]),
        next_action_at=r["next_action_at"],
        promised_date=r["promised_date"],
        promised_amount=r["promised_amount"],
        claimed_paid_amount=r["claimed_paid_amount"],
        claimed_paid_utr=r["claimed_paid_utr"],
        paid_amount=paid_amount,
        remaining_amount=max(0, amount_inr - paid_amount),
        paid_claim_count=int(r.get("paid_claim_count") or 0),
        dispute_reason=r["dispute_reason"],
        pending_review=parse_json_col(r.get("pending_review_json"), None),
        tags=parse_json_col(r.get("tags_json"), []),
        last_reply_summary=r["last_reply_summary"],
        last_reply_at=r["last_reply_at"],
        closed_note=r["closed_note"],
        updated_at=r["updated_at"],
    )


SORT_COLUMNS = {
    "invoice_no": "i.invoice_no",
    "customer_name": "c.name",
    "amount_inr": "i.amount_inr",
    "due_date": "i.due_date",
    "status": "i.status",
    "next_action_at": "i.next_action_at",
    "updated_at": "i.updated_at",
}


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "ms_per_day": settings.ms_per_day,
        "email_dry_run": settings.email_dry_run,
        "gemini_configured": bool(settings.gemini_api_key.strip()),
        "next_wake_at": scheduler.next_wake_at,
        "smtp_circuit": smtp_circuit.snapshot(),
    }


@app.post("/api/smtp/reset-circuit")
def reset_smtp_circuit() -> dict[str, Any]:
    smtp_circuit.reset()
    scheduler.reschedule()
    broadcaster.publish("update", {"source": "smtp_circuit_reset"})
    return {"ok": True, "smtp_circuit": smtp_circuit.snapshot()}


@app.get("/api/events")
async def stream_events() -> StreamingResponse:
    """Server-Sent Events stream: pushes updates to the UI only when state actually changes."""
    return StreamingResponse(
        broadcaster.subscribe(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.api_route(
    "/api/invoices/query",
    methods=["POST", "QUERY"],
    response_model=PaginatedInvoicesResponse,
)
@app.api_route(
    "/api/invoices",
    methods=["QUERY"],
    response_model=PaginatedInvoicesResponse,
)
def query_invoices(req: InvoiceQueryRequest) -> PaginatedInvoicesResponse:
    """
    Paginated, filterable invoice query endpoint supporting both HTTP QUERY and POST.
    """
    where: list[str] = []
    params: list[Any] = []

    if req.status:
        where.append("i.status = ?")
        params.append(req.status)
    if req.attention_reason:
        where.append("i.attention_reason = ?")
        params.append(req.attention_reason)
    if req.customer_id is not None:
        where.append("i.customer_id = ?")
        params.append(req.customer_id)
    if req.min_amount is not None:
        where.append("i.amount_inr >= ?")
        params.append(req.min_amount)
    if req.max_amount is not None:
        where.append("i.amount_inr <= ?")
        params.append(req.max_amount)
    if req.tag:
        where.append("i.tags_json LIKE ?")
        params.append(f'%"{req.tag}"%')
    if req.search and req.search.strip():
        q = f"%{req.search.strip()}%"
        where.append(
            "(i.invoice_no LIKE ? OR c.name LIKE ? OR c.contact_name LIKE ? OR COALESCE(i.last_reply_summary, '') LIKE ?)"
        )
        params.extend([q, q, q, q])

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    sort_col = SORT_COLUMNS.get(req.sort_by, "i.invoice_no")
    sort_dir = "DESC" if req.sort_dir == "desc" else "ASC"

    offset = (req.page - 1) * req.page_size

    with db_session() as conn:
        total = int(
            conn.execute(
                f"""
                SELECT COUNT(*) AS cnt
                FROM invoices i
                JOIN customers c ON c.id = i.customer_id
                {where_sql}
                """,
                params,
            ).fetchone()["cnt"]
        )

        rows = conn.execute(
            f"""
            SELECT i.*, c.name AS customer_name, c.contact_name, c.contact_email, c.test_email
            FROM invoices i
            JOIN customers c ON c.id = i.customer_id
            {where_sql}
            ORDER BY {sort_col} {sort_dir}, i.id ASC
            LIMIT ? OFFSET ?
            """,
            [*params, req.page_size, offset],
        ).fetchall()

        count_rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM invoices GROUP BY status"
        ).fetchall()
        counts = {r["status"]: int(r["cnt"]) for r in count_rows}
        counts["all"] = sum(counts.values())

    items = [_row_to_invoice_summary(r) for r in rows]
    total_pages = max(1, math.ceil(total / req.page_size))
    return PaginatedInvoicesResponse(
        items=items,
        total=total,
        page=req.page,
        page_size=req.page_size,
        total_pages=total_pages,
        counts=counts,
    )


@app.get("/api/invoices/{invoice_id}")
def get_invoice_detail(invoice_id: int) -> dict[str, Any]:
    with db_session() as conn:
        row = conn.execute(
            """
            SELECT i.*, c.name AS customer_name, c.contact_name, c.contact_email, c.test_email
            FROM invoices i
            JOIN customers c ON c.id = i.customer_id
            WHERE i.id = ?
            """,
            (invoice_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Invoice not found")

        summary = _row_to_invoice_summary(row)

        messages = [
            {
                "id": int(m["id"]),
                "direction": m["direction"],
                "message_id": m["message_id"],
                "from_email": m["from_email"],
                "to_email": m["to_email"],
                "subject": m["subject"],
                "body": m["body"],
                "confidence": m["confidence"],
                "llm_output": parse_json_col(m["llm_output_json"], None),
                "created_at": m["created_at"],
            }
            for m in conn.execute(
                """
                SELECT m.* FROM messages m
                JOIN invoice_messages im ON im.message_id = m.id
                WHERE im.invoice_id = ?
                ORDER BY m.id DESC
                """,
                (invoice_id,),
            ).fetchall()
        ]

        activity = [
            {
                "id": int(a["id"]),
                "actor": a["actor"],
                "event_type": a["event_type"],
                "from_status": a["from_status"],
                "to_status": a["to_status"],
                "reason": a["reason"],
                "metadata": parse_json_col(a["metadata_json"], None),
                "created_at": a["created_at"],
            }
            for a in conn.execute(
                """
                SELECT * FROM activity_log
                WHERE invoice_id = ?
                ORDER BY id DESC
                LIMIT 50
                """,
                (invoice_id,),
            ).fetchall()
        ]

    return {
        "invoice": summary.model_dump(),
        "messages": messages,
        "activity": activity,
    }


@app.post("/api/invoices/{invoice_id}/action")
def invoice_human_action(
    invoice_id: int,
    req: HumanActionRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    try:
        res = apply_human_action(invoice_id, req, idempotency_key=idempotency_key)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not res.get("idempotent_replay"):
        if res.get("reschedule"):
            scheduler.reschedule()
        broadcaster.publish("update", {"source": "human_action", "invoice_id": invoice_id})
    return res


@app.post("/api/chasing/start")
def start_chasing(invoice_ids: list[int] | None = None) -> dict[str, Any]:
    res = start_chasing_invoices(invoice_ids)
    scheduler.reschedule()
    return res


@app.post("/api/chasing/tick")
def manual_tick() -> dict[str, Any]:
    res = process_due_invoices_sync()
    scheduler.reschedule()
    return res


@app.post("/api/reset")
def reset_workspace() -> dict[str, Any]:
    res = seed_from_csv(force_reset=True)
    scheduler.reschedule()
    broadcaster.publish("update", {"source": "reset"})
    return res


@app.post("/api/webhooks/inbound-email")
async def inbound_email_webhook(payload: InboundEmailPayload) -> dict[str, Any]:
    """
    Receives inbound customer replies (from an external webhook provider or UI simulator)
    and runs the exact same classification + state transition pipeline as IMAP.
    """
    return await asyncio.to_thread(process_inbound_email_sync, payload)


@app.get("/api/activity")
def list_activity(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=40, ge=1, le=200),
    invoice_id: int | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    where: list[str] = []
    params: list[Any] = []
    if invoice_id is not None:
        where.append("a.invoice_id = ?")
        params.append(invoice_id)
    if actor:
        where.append("a.actor = ?")
        params.append(actor)

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    offset = (page - 1) * page_size

    with db_session() as conn:
        total = int(
            conn.execute(f"SELECT COUNT(*) AS cnt FROM activity_log a {where_sql}", params).fetchone()[
                "cnt"
            ]
        )
        rows = conn.execute(
            f"""
            SELECT a.*, i.invoice_no, c.name AS customer_name
            FROM activity_log a
            LEFT JOIN invoices i ON i.id = a.invoice_id
            LEFT JOIN customers c ON c.id = i.customer_id
            {where_sql}
            ORDER BY a.id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, page_size, offset],
        ).fetchall()

    items = [
        {
            "id": int(r["id"]),
            "invoice_id": r["invoice_id"],
            "invoice_no": r["invoice_no"],
            "customer_name": r["customer_name"],
            "actor": r["actor"],
            "event_type": r["event_type"],
            "from_status": r["from_status"],
            "to_status": r["to_status"],
            "reason": r["reason"],
            "metadata": parse_json_col(r["metadata_json"], None),
            "created_at": r["created_at"],
        }
        for r in rows
    ]
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, math.ceil(total / page_size)),
    }


@app.get("/api/customers")
def list_customers() -> dict[str, Any]:
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT c.*, COUNT(i.id) AS invoice_count, SUM(i.amount_inr) AS total_amount
            FROM customers c
            LEFT JOIN invoices i ON i.customer_id = c.id
            GROUP BY c.id
            ORDER BY c.name ASC
            """
        ).fetchall()
    return {
        "items": [
            {
                "id": int(r["id"]),
                "name": r["name"],
                "contact_name": r["contact_name"],
                "contact_email": r["contact_email"],
                "test_email": r["test_email"],
                "effective_email": resolve_customer_email(
                    r["contact_email"], r["test_email"], r["name"]
                ),
                "invoice_count": int(r["invoice_count"] or 0),
                "total_amount": int(r["total_amount"] or 0),
            }
            for r in rows
        ]
    }


@app.patch("/api/customers/{customer_id}/email")
def update_customer_test_email(
    customer_id: int, req: CustomerEmailOverrideRequest
) -> dict[str, Any]:
    with db_session() as conn:
        row = conn.execute("SELECT id FROM customers WHERE id = ?", (customer_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Customer not found")
        conn.execute(
            "UPDATE customers SET test_email = ? WHERE id = ?",
            (req.test_email.strip() if req.test_email else None, customer_id),
        )
    return {"ok": True}


@app.get("/api/settings")
def get_settings_info() -> dict[str, Any]:
    return {
        "ms_per_day": settings.ms_per_day,
        "final_wait_days": settings.final_wait_days,
        "confidence_threshold": settings.confidence_threshold,
        "email_dry_run": settings.email_dry_run,
        "gmail_configured": bool(settings.gmail_user and settings.gmail_app_password),
        "gmail_user": settings.gmail_user,
        "test_customer_email_override": settings.test_customer_email_override,
        "gemini_configured": bool(settings.gemini_api_key.strip()),
        "gemini_model": settings.gemini_model,
        "gemini_complex_model": settings.gemini_complex_model,
        "next_wake_at": scheduler.next_wake_at,
        "smtp_circuit": smtp_circuit.snapshot(),
        "playbook": load_playbook(),
    }


@app.patch("/api/settings")
def update_settings_info(req: SettingsUpdateRequest) -> dict[str, Any]:
    if req.ms_per_day is not None:
        settings.ms_per_day = req.ms_per_day
    if req.final_wait_days is not None:
        settings.final_wait_days = req.final_wait_days
    if req.confidence_threshold is not None:
        settings.confidence_threshold = req.confidence_threshold
    if req.email_dry_run is not None:
        settings.email_dry_run = req.email_dry_run
    if req.test_customer_email_override is not None:
        settings.test_customer_email_override = req.test_customer_email_override.strip()
    scheduler.reschedule()
    return get_settings_info()


@app.get("/api/sample-replies")
def get_sample_replies() -> dict[str, Any]:
    """Parses sample_replies.md so the UI simulator can replay any of the 41 test replies."""
    path = Path(ROOT_DIR / "sample_replies.md")
    if not path.exists():
        return {"items": []}

    text = path.read_text(encoding="utf-8")
    pattern = re.compile(
        r"^\s*(\d+)\.\s+\*\*(.+?)\*\*\s*\n\s*>\s*(.+)$",
        re.MULTILINE,
    )
    items = []
    for match in pattern.finditer(text):
        idx = int(match.group(1))
        header = match.group(2).strip()
        body = match.group(3).strip()
        parts = [p.strip() for p in header.split(",")]
        customer = parts[0]
        invoices = [p for p in parts[1:] if p.upper().startswith("INV-")]
        items.append(
            {
                "id": idx,
                "customer": customer,
                "invoices": invoices,
                "body": body,
            }
        )
    return {"items": items}
