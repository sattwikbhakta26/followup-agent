from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

TEST_DB = Path(__file__).resolve().parent / "test_followup.db"
os.environ["DATABASE_PATH"] = str(TEST_DB)
os.environ["EMAIL_DRY_RUN"] = "true"
os.environ["GEMINI_API_KEY"] = ""
os.environ["MS_PER_DAY"] = "5000"

from app.config import settings  # noqa: E402
from app.db import db_session, utc_now_ms  # noqa: E402
from app.main import app  # noqa: E402
from app.models import ExtractedInvoiceAction, ReplyExtractionResult  # noqa: E402


@pytest.fixture(autouse=True)
def reset_env_and_db():
    settings.database_path = str(TEST_DB)
    settings.email_dry_run = True
    settings.gemini_api_key = ""
    settings.gemini_model = "gemini-3.5-flash-lite"
    settings.gemini_complex_model = "gemini-3.5-flash"
    settings.ms_per_day = 5000
    settings.final_wait_days = 3
    settings.confidence_threshold = 0.75
    settings.test_customer_email_override = ""
    if TEST_DB.exists():
        TEST_DB.unlink()
    yield
    if TEST_DB.exists():
        TEST_DB.unlink()


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def get_inv(client: TestClient, invoice_no: str) -> dict[str, Any]:
    items = client.post("/api/invoices/query", json={"search": invoice_no}).json()["items"]
    return next(i for i in items if i["invoice_no"] == invoice_no)


def get_detail(client: TestClient, inv_id: int) -> dict[str, Any]:
    return client.get(f"/api/invoices/{inv_id}").json()


def post_reply(
    client: TestClient,
    *,
    body: str,
    customer_name: str | None = None,
    invoice_no: str | None = None,
    from_email: str = "test@example.com",
    subject: str = "Re: Payment reminder",
    message_id: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> dict[str, Any]:
    res = client.post(
        "/api/webhooks/inbound-email",
        json={
            "from_email": from_email,
            "subject": subject,
            "body": body,
            "customer_name": customer_name,
            "invoice_no": invoice_no,
            "message_id": message_id,
            "in_reply_to": in_reply_to,
            "references": references,
        },
    )
    assert res.status_code == 200
    return res.json()


def force_due(inv_id: int) -> None:
    with db_session() as conn:
        conn.execute(
            "UPDATE invoices SET next_action_at = ? WHERE id = ?",
            (utc_now_ms() - 1000, inv_id),
        )


def make_action(invoice_no: str = "INV-101", intent: str = "promise_to_pay", **kw: Any) -> ExtractedInvoiceAction:
    defaults: dict[str, Any] = {
        "invoice_no": invoice_no,
        "intent": intent,
        "confidence": 0.92,
        "is_overlapping": False,
        "promised_date": "2026-12-30" if intent == "promise_to_pay" else None,
        "promised_amount": 75090 if intent == "promise_to_pay" else None,
        "claimed_paid_amount": 75090 if intent == "says_paid" else None,
        "utr_or_ref": "UTR12345678" if intent == "says_paid" else None,
        "dispute_reason": "Damaged goods" if intent == "dispute" else None,
        "other_category": "ack" if intent == "other" else None,
        "summary": f"Summary for {intent}",
        "reason": f"Reason for {intent}",
    }
    defaults.update(kw)
    return ExtractedInvoiceAction(**defaults)


def make_extraction(*actions: ExtractedInvoiceAction, note: str = "matched") -> ReplyExtractionResult:
    return ReplyExtractionResult(customer_match_note=note, actions=list(actions))
