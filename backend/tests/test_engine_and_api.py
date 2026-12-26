from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app import engine
from app.config import settings
from app.db import db_session, parse_json_col
from app.models import HumanActionRequest
from app.seed import load_playbook, resolve_customer_email, slugify
from tests.conftest import force_due, get_detail, get_inv, make_action, post_reply


def test_playbook_exhaustion_and_outbox_idempotency(client, monkeypatch):
    monkeypatch.setattr(engine.scheduler, "reschedule", lambda: None)
    inv = get_inv(client, "INV-101")
    assert client.post("/api/chasing/start", json=[inv["id"]]).json()["started"] == 1
    # Starting an already-chasing invoice is a no-op
    assert client.post("/api/chasing/start", json=[inv["id"]]).json()["started"] == 0

    for expected_step in (1, 2, 3):
        force_due(inv["id"])
        res = client.post("/api/chasing/tick").json()
        assert res["emails_sent"] == 1
        d = get_detail(client, inv["id"])
        assert d["invoice"]["current_step"] == expected_step

    # Duplicate outbox send for same (invoice, cycle, step) is blocked by UNIQUE lock
    with db_session() as conn:
        row = dict(
            conn.execute(
                """
                SELECT i.*, c.name AS customer_name, c.contact_name, c.contact_email, c.test_email
                FROM invoices i JOIN customers c ON c.id = i.customer_id WHERE i.id = ?
                """,
                (inv["id"],),
            ).fetchone()
        )
        assert engine._send_playbook_step(conn, row, load_playbook(), 1) is False
        assert engine._send_playbook_step(conn, row, load_playbook(), 99) is False

    # Grace period expires -> escalated to no_reply
    force_due(inv["id"])
    assert client.post("/api/chasing/tick").json()["escalated"] == 1
    d = get_detail(client, inv["id"])
    assert d["invoice"]["status"] == "needs_attention"
    assert d["invoice"]["attention_reason"] == "no_reply"

    # Human resumes chasing -> cycle 2
    assert client.post(f"/api/invoices/{inv['id']}/action", json={"action": "resume_chasing"}).json()["status"] == "chasing"
    assert get_detail(client, inv["id"])["invoice"]["chase_cycle"] == 2


def test_smtp_failure_marks_outbox_failed(client, monkeypatch):
    inv = get_inv(client, "INV-102")
    client.post("/api/chasing/start", json=[inv["id"]])
    monkeypatch.setattr(engine, "send_email_sync", lambda **_: (_ for _ in ()).throw(RuntimeError("SMTP down")))
    force_due(inv["id"])
    assert client.post("/api/chasing/tick").json()["emails_sent"] == 0
    with db_session() as conn:
        row = conn.execute("SELECT status, error FROM outbox_sends WHERE invoice_id = ?", (inv["id"],)).fetchone()
        assert row["status"] == "failed" and "SMTP down" in row["error"]


@pytest.mark.parametrize(
    "date_arg,ms_per_day",
    [
        (None, 5000),
        ("not-a-date", 5000),
        ((datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d"), 5000),
        ((datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%d"), 5000),
        ((datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%d"), 86_400_000),
    ],
)
def test_compute_promise_wake_ms_branches(date_arg, ms_per_day):
    settings.ms_per_day = ms_per_day
    assert engine._compute_promise_wake_ms(date_arg) > 0


def test_promise_escalation_dispute_and_terminal_guard(client, monkeypatch):
    monkeypatch.setattr(engine.scheduler, "reschedule", lambda: None)
    # Promise -> date passes -> escalated -> close
    inv1 = get_inv(client, "INV-101")
    post_reply(client, body="We will pay by 30th Dec.", customer_name="Sharma Traders", invoice_no="INV-101")
    assert get_detail(client, inv1["id"])["invoice"]["status"] == "promised"
    force_due(inv1["id"])
    assert client.post("/api/chasing/tick").json()["escalated"] == 1
    assert get_detail(client, inv1["id"])["invoice"]["attention_reason"] == "promise_date_passed"
    assert client.post(f"/api/invoices/{inv1['id']}/action", json={"action": "close", "note": "Written off"}).json()["status"] == "closed"

    # Reply on already-closed invoice is ignored without mutating status
    post_reply(client, body="Already paid.", customer_name="Sharma Traders", invoice_no="INV-101")
    assert get_detail(client, inv1["id"])["invoice"]["status"] == "closed"

    # Dispute -> resolve_dispute -> resumes chasing
    inv3 = get_inv(client, "INV-103")
    post_reply(client, body="2 coils were damaged, raise credit note.", customer_name="Kaveri Steel Works", invoice_no="INV-103")
    assert get_detail(client, inv3["id"])["invoice"]["attention_reason"] == "dispute"
    assert client.post(f"/api/invoices/{inv3['id']}/action", json={"action": "resolve_dispute", "note": "CN issued"}).json()["status"] == "chasing"


@pytest.mark.parametrize("override_intent,expected_status", [
    ("promise_to_pay", "promised"),
    ("says_paid", "needs_attention"),
    ("dispute", "needs_attention"),
    ("other", "chasing"),
])
def test_review_approve_and_override_paths(client, override_intent, expected_status):
    inv = get_inv(client, "INV-121")
    # Overlapping reply triggers needs_review
    post_reply(
        client,
        body="Paid Rs 2,00,000 today. Balance will follow by month end.",
        customer_name="Nilgiri Tea Estates",
        invoice_no="INV-121",
    )
    assert get_detail(client, inv["id"])["invoice"]["attention_reason"] == "needs_review"

    res = client.post(
        f"/api/invoices/{inv['id']}/action",
        json={
            "action": "override_review",
            "override_intent": override_intent,
            "promised_date": "2027-01-15",
            "promised_amount": 170900,
            "note": f"Overrode to {override_intent}",
        },
    )
    assert res.status_code == 200
    assert res.json()["status"] == expected_status


def test_approve_review_other_and_error_paths(client):
    inv = get_inv(client, "INV-104")
    # Manually place low-confidence 'other' suggestion in pending_review
    with db_session() as conn:
        engine.apply_extracted_action(
            conn,
            invoice_id=inv["id"],
            action=make_action("INV-104", "other", confidence=0.5),
            message_db_id=0,
        )
    assert client.post(f"/api/invoices/{inv['id']}/action", json={"action": "approve_review"}).json()["status"] == "chasing"

    # Error branches: 404, missing pending_review, missing override_intent, missing invoice in apply_extracted_action
    assert client.get("/api/invoices/999999").status_code == 404
    assert client.post("/api/invoices/999999/action", json={"action": "close"}).status_code == 404
    assert client.post(f"/api/invoices/{inv['id']}/action", json={"action": "approve_review"}).status_code == 400
    assert client.post(f"/api/invoices/{inv['id']}/action", json={"action": "override_review"}).status_code == 400
    assert client.patch("/api/customers/999999/email", json={"test_email": "a@b.com"}).status_code == 404
    with db_session() as conn:
        assert engine.apply_extracted_action(conn, invoice_id=999999, action=make_action(), message_db_id=0) == "not_found"
    with pytest.raises(ValueError):
        engine.apply_human_action(inv["id"], HumanActionRequest.model_construct(action="invalid"))


def test_query_filters_customers_settings_activity_and_reset(client):
    assert client.get("/api/health").json()["ok"] is True
    assert len(client.get("/api/sample-replies").json()["items"]) == 41

    # Query with every filter populated
    q = client.post(
        "/api/invoices/query",
        json={
            "page": 1,
            "page_size": 10,
            "status": "pending",
            "customer_id": 1,
            "min_amount": 50000,
            "max_amount": 100000,
            "search": "INV-",
            "sort_by": "amount_inr",
            "sort_dir": "desc",
        },
    ).json()
    assert q["total"] >= 1

    # Tag & attention_reason filter + activity actor filter
    inv = get_inv(client, "INV-105")
    post_reply(client, body="Can you resend the invoice copy?", customer_name="Patel Packaging", invoice_no="INV-105")
    assert client.post("/api/invoices/query", json={"tag": "resend_invoice"}).json()["total"] == 1
    assert client.post("/api/invoices/query", json={"attention_reason": "dispute"}).json()["total"] == 0
    assert client.get(f"/api/activity?invoice_id={inv['id']}&actor=agent").json()["total"] >= 1

    # Customers & per-customer test email override + slug helper
    custs = client.get("/api/customers").json()["items"]
    assert len(custs) == 20
    assert client.patch(f"/api/customers/{custs[0]['id']}/email", json={"test_email": "me+cust@gmail.com"}).json()["ok"] is True
    assert slugify("Sharma Traders!") == "sharma-traders"
    settings.test_customer_email_override = "me+{slug}@gmail.com"
    assert resolve_customer_email("a@b.com", None, "Sharma Traders") == "me+sharma-traders@gmail.com"
    settings.test_customer_email_override = "plain@gmail.com"
    assert resolve_customer_email("a@b.com", None, "Sharma Traders") == "plain@gmail.com"
    assert resolve_customer_email("a@b.com", "direct@gmail.com", "Sharma Traders") == "direct@gmail.com"

    # Settings PATCH + IMAP poll (dry-run) + Reset + Start all
    upd = client.patch(
        "/api/settings",
        json={
            "ms_per_day": 12000,
            "final_wait_days": 2,
            "confidence_threshold": 0.8,
            "email_dry_run": True,
            "test_customer_email_override": "",
        },
    ).json()
    assert upd["ms_per_day"] == 12000 and upd["final_wait_days"] == 2
    assert client.post("/api/chasing/start").json()["started"] == 43
    assert client.post("/api/reset").json()["invoices_created"] == 43
    assert parse_json_col("bad-json", ["fallback"]) == ["fallback"]


def test_single_alarm_scheduler_lifecycle(client):
    async def run():
        s = engine.SingleAlarmScheduler()
        s.start()
        s.reschedule()
        await asyncio.sleep(0.05)
        await s.stop()

    asyncio.run(run())
