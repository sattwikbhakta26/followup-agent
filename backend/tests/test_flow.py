from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

# Point tests at an isolated temporary SQLite DB and dry-run mode
TEST_DB = Path(__file__).resolve().parent / "test_followup.db"
os.environ["DATABASE_PATH"] = str(TEST_DB)
os.environ["EMAIL_DRY_RUN"] = "true"
os.environ["GEMINI_API_KEY"] = ""
os.environ["MS_PER_DAY"] = "5000"

from app.main import app  # noqa: E402


@pytest.fixture(autouse=True)
def clean_db():
    if TEST_DB.exists():
        TEST_DB.unlink()
    yield
    if TEST_DB.exists():
        TEST_DB.unlink()


def test_end_to_end_invoice_lifecycle():
    with TestClient(app) as client:
        # 1. Seeded 43 invoices from invoices.csv
        res = client.post("/api/invoices/query", json={"page": 1, "page_size": 10})
        assert res.status_code == 200
        body = res.json()
        assert body["total"] == 43
        assert len(body["items"]) == 10
        assert body["total_pages"] == 5

        # 2. Also supports HTTP QUERY method with filters
        qres = client.request(
            "QUERY",
            "/api/invoices",
            json={"page": 1, "page_size": 20, "search": "Sharma", "min_amount": 70000},
        )
        assert qres.status_code == 200
        qbody = qres.json()
        assert qbody["total"] == 2
        inv_101 = next(i for i in qbody["items"] if i["invoice_no"] == "INV-101")

        # 3. Start chasing and tick once -> Step 1 sent
        start_res = client.post("/api/chasing/start", json=[inv_101["id"]])
        assert start_res.status_code == 200
        assert start_res.json()["started"] == 1

        tick_res = client.post("/api/chasing/tick")
        assert tick_res.status_code == 200
        detail = client.get(f"/api/invoices/{inv_101['id']}").json()
        assert detail["invoice"]["status"] == "chasing"
        assert detail["invoice"]["current_step"] == 1
        assert len(detail["messages"]) == 1

        # 4. Inbound 'other' reply ("Noted.") -> logs and stays chasing
        other_res = client.post(
            "/api/webhooks/inbound-email",
            json={
                "from_email": "sharma.traders@example.com",
                "subject": "Re: Payment reminder: INV-101",
                "body": "Noted.",
                "customer_name": "Sharma Traders",
                "invoice_no": "INV-101",
            },
        )
        assert other_res.status_code == 200
        detail = client.get(f"/api/invoices/{inv_101['id']}").json()
        assert detail["invoice"]["status"] == "chasing"
        assert "ack" in detail["invoice"]["tags"]

        # 5. Inbound 'says_paid' -> moves to needs_attention (says_paid)
        paid_res = client.post(
            "/api/webhooks/inbound-email",
            json={
                "from_email": "sharma.traders@example.com",
                "subject": "Re: Payment reminder: INV-101",
                "body": "Payment done yesterday via NEFT. UTR: HDFCN52026122104471. Please check.",
                "customer_name": "Sharma Traders",
                "invoice_no": "INV-101",
            },
        )
        assert paid_res.status_code == 200
        detail = client.get(f"/api/invoices/{inv_101['id']}").json()
        assert detail["invoice"]["status"] == "needs_attention"
        assert detail["invoice"]["attention_reason"] == "says_paid"
        assert detail["invoice"]["claimed_paid_utr"] == "HDFCN52026122104471"
        assert detail["invoice"]["paid_claim_count"] == 1

        # 6. Human marks not_received -> resumes chasing (cycle 2)
        act_res = client.post(
            f"/api/invoices/{inv_101['id']}/action",
            json={"action": "not_received", "note": "Not seen in bank statement yet"},
        )
        assert act_res.status_code == 200
        detail = client.get(f"/api/invoices/{inv_101['id']}").json()
        assert detail["invoice"]["status"] == "chasing"
        assert detail["invoice"]["chase_cycle"] == 2
        assert "previously_not_received" in detail["invoice"]["tags"]

        # 7. Customer claims paid a 2nd time -> repeat_paid_claim tag added
        paid_res_2 = client.post(
            "/api/webhooks/inbound-email",
            json={
                "from_email": "sharma.traders@example.com",
                "subject": "Re: Payment reminder: INV-101",
                "body": "Already paid, please check again.",
                "customer_name": "Sharma Traders",
                "invoice_no": "INV-101",
            },
        )
        assert paid_res_2.status_code == 200
        detail = client.get(f"/api/invoices/{inv_101['id']}").json()
        assert detail["invoice"]["paid_claim_count"] == 2
        assert "repeat_paid_claim" in detail["invoice"]["tags"]

        # 8. Human confirms paid -> terminal paid
        confirm_res = client.post(
            f"/api/invoices/{inv_101['id']}/action",
            json={"action": "confirm_paid", "note": "Verified in HDFC"},
        )
        assert confirm_res.status_code == 200
        detail = client.get(f"/api/invoices/{inv_101['id']}").json()
        assert detail["invoice"]["status"] == "paid"

        # 9. Overlapping reply (paid + balance promise) -> routes to needs_review -> human approves -> precedent saved
        inv_121 = client.post("/api/invoices/query", json={"search": "INV-121"}).json()["items"][0]
        overlap_res = client.post(
            "/api/webhooks/inbound-email",
            json={
                "from_email": "finance.nilgiritea@example.com",
                "subject": "Re: Payment reminder: INV-121",
                "body": "Paid Rs 2,00,000 against INV-121 today. Balance will follow by month end.",
                "customer_name": "Nilgiri Tea Estates",
                "invoice_no": "INV-121",
            },
        )
        assert overlap_res.status_code == 200
        d121 = client.get(f"/api/invoices/{inv_121['id']}").json()
        assert d121["invoice"]["status"] == "needs_attention"
        assert d121["invoice"]["attention_reason"] == "needs_review"
        assert "overlapping_reply" in d121["invoice"]["tags"]

        approve_res = client.post(
            f"/api/invoices/{inv_121['id']}/action",
            json={"action": "approve_review", "note": "Verify 2L partial payment first"},
        )
        assert approve_res.status_code == 200
        d121_after = client.get(f"/api/invoices/{inv_121['id']}").json()
        assert d121_after["invoice"]["attention_reason"] == "says_paid"

        # 10. Activity feed records all events with reasons
        act_feed = client.get("/api/activity?page=1&page_size=20").json()
        assert act_feed["total"] > 10
        assert all(item["reason"] for item in act_feed["items"])


def test_partial_payment_idempotency_key():
    with TestClient(app) as client:
        inv = client.post("/api/invoices/query", json={"search": "INV-133"}).json()["items"][0]
        headers = {"Idempotency-Key": "partial-inv-133-attempt-1"}

        r1 = client.post(
            f"/api/invoices/{inv['id']}/action",
            json={"action": "confirm_partial_paid", "confirmed_amount": 15000, "note": "NEFT part 1"},
            headers=headers,
        )
        assert r1.status_code == 200
        assert not r1.json().get("idempotent_replay")

        # Duplicate retry with the exact same Idempotency-Key must NOT deduct 15000 a second time
        r2 = client.post(
            f"/api/invoices/{inv['id']}/action",
            json={"action": "confirm_partial_paid", "confirmed_amount": 15000, "note": "NEFT part 1"},
            headers=headers,
        )
        assert r2.status_code == 200
        assert r2.json().get("idempotent_replay") is True

        detail = client.get(f"/api/invoices/{inv['id']}").json()["invoice"]
        assert detail["paid_amount"] == 15000
        assert detail["remaining_amount"] == detail["amount_inr"] - 15000
        assert "partially_paid" in detail["tags"]


def test_smtp_recipient_bounce_and_global_circuit_breaker(monkeypatch):
    import smtplib
    from app import engine

    engine.smtp_circuit.reset()

    with TestClient(app) as client:
        monkeypatch.setattr(engine.scheduler, "reschedule", lambda: None)

        # 1. Per-invoice permanent recipient bounce -> hands off to human ('delivery_failed'), circuit stays closed
        inv1 = client.post("/api/invoices/query", json={"search": "INV-105"}).json()["items"][0]
        client.post("/api/chasing/start", json=[inv1["id"]])

        def raise_bounce(**_kwargs):
            raise smtplib.SMTPRecipientsRefused({"bad@example.com": (550, b"User unknown")})

        monkeypatch.setattr(engine, "send_email_sync", raise_bounce)
        client.post("/api/chasing/tick")

        d1 = client.get(f"/api/invoices/{inv1['id']}").json()["invoice"]
        assert d1["status"] == "needs_attention"
        assert d1["attention_reason"] == "delivery_failed"
        assert engine.smtp_circuit.is_open is False

        # 2. Global SMTP outage (3 consecutive provider errors) -> opens circuit breaker instead of flooding Needs attention
        inv2 = client.post("/api/invoices/query", json={"search": "INV-106"}).json()["items"][0]
        client.post("/api/chasing/start", json=[inv2["id"]])

        def raise_outage(**_kwargs):
            raise OSError("SMTP server unreachable")

        monkeypatch.setattr(engine, "send_email_sync", raise_outage)
        for _ in range(3):
            from app.db import db_session, utc_now_ms

            with db_session() as conn:
                conn.execute(
                    "UPDATE invoices SET next_action_at = ? WHERE id = ?",
                    (utc_now_ms() - 1000, inv2["id"]),
                )
            client.post("/api/chasing/tick")

        assert engine.smtp_circuit.is_open is True
        d2 = client.get(f"/api/invoices/{inv2['id']}").json()["invoice"]
        assert d2["status"] == "chasing"  # NOT dumped into needs_attention

        # 3. Reset circuit endpoint restores normal operation
        reset_res = client.post("/api/smtp/reset-circuit")
        assert reset_res.status_code == 200
        assert reset_res.json()["smtp_circuit"]["is_open"] is False


def test_merge_duplicate_invoice_actions():
    from app.classifier import _merge_duplicate_invoice_actions
    from app.models import ExtractedInvoiceAction

    inv_by_no = {"INV-121": {"id": 21, "invoice_no": "INV-121"}}
    actions = [
        ExtractedInvoiceAction(
            invoice_no="INV-121",
            intent="promise_to_pay",
            confidence=0.9,
            is_overlapping=True,
            promised_date="2026-12-31",
            promised_amount=170900,
            summary="Balance by month end.",
            reason="Promised remaining balance.",
        ),
        ExtractedInvoiceAction(
            invoice_no="INV-121",
            intent="says_paid",
            confidence=0.95,
            is_overlapping=True,
            claimed_paid_amount=200000,
            utr_or_ref="UTR999",
            summary="Paid Rs 2L today.",
            reason="Partial payment claimed.",
        ),
    ]
    merged = _merge_duplicate_invoice_actions(actions, inv_by_no)
    assert len(merged) == 1
    _, act = merged[0]
    assert act.intent == "says_paid"
    assert act.is_overlapping is True
    assert act.claimed_paid_amount == 200000
    assert act.utr_or_ref == "UTR999"
    assert act.promised_date == "2026-12-31"
    assert act.promised_amount == 170900
