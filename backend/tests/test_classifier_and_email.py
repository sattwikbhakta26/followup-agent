from __future__ import annotations

from email.message import EmailMessage

import pytest

from app import classifier, email_service
from app.config import settings
from app.db import db_session
from app.models import ExtractedInvoiceAction
from tests.conftest import get_detail, get_inv, make_action, make_extraction, post_reply


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, None),
        ("", None),
        ("   ", None),
        (48, 48),
        (48.6, 49),
        ("Rs 1,20,000", 120000),
        ("₹40,670", 40670),
        (["bad"], None),
    ],
)
def test_pydantic_amount_coercion(raw, expected):
    act = make_action(promised_amount=raw)
    assert act.promised_amount == expected


@pytest.mark.parametrize(
    "raw_body,expected",
    [
        ("Paid today.\n\nOn Fri, Dec 25 wrote:\n> old text", "Paid today."),
        ("Will pay.\n-----Original Message-----\nold", "Will pay."),
        ("Noted.\nFrom: ar@test.com\nSent: Mon\nold", "Noted."),
        ("> quoted only", "> quoted only"),
    ],
)
def test_strip_quoted_reply(raw_body, expected):
    assert email_service.strip_quoted_reply(raw_body) == expected


def test_smtp_and_imap_mocked_transport(monkeypatch):
    settings.email_dry_run = False
    settings.gmail_user = "agent@gmail.com"
    settings.gmail_app_password = "apppassword"

    sent_msgs: list[EmailMessage] = []

    class FakeSMTP:
        def __init__(self, *_a, **_kw): pass
        def __enter__(self): return self
        def __exit__(self, *_a): pass
        def ehlo(self): pass
        def starttls(self): pass
        def login(self, *_a): pass
        def send_message(self, msg): sent_msgs.append(msg)

    monkeypatch.setattr(email_service.smtplib, "SMTP", FakeSMTP)
    res = email_service.send_email_sync(
        to_email="cust@gmail.com",
        subject="Reminder",
        body="Hello",
        message_id="<m1@gmail.com>",
        in_reply_to="<m0@gmail.com>",
        references="<m-root@gmail.com> <m0@gmail.com>",
    )
    assert res["mode"] == "smtp" and len(sent_msgs) == 1
    assert sent_msgs[0]["References"] == "<m-root@gmail.com> <m0@gmail.com>"

    # Also test plain non-multipart body + MIME encoded header + IMAP exception handling
    assert email_service._decode_mime_header(None) == ""
    assert email_service._decode_mime_header("=?utf-8?B?SGVsbG8=?=") == "Hello"
    plain_msg = EmailMessage()
    plain_msg.set_content("Plain body")
    assert email_service._extract_plain_body(plain_msg).strip() == "Plain body"

    # Mock IMAP returning one self-sent email (skipped) and one real multipart customer reply
    m_self = EmailMessage()
    m_self["From"] = "agent@gmail.com"
    m_self["To"] = "cust@gmail.com"
    m_self["Subject"] = "Self"
    m_self.set_content("ignore me")

    m_cust = EmailMessage()
    m_cust["From"] = "Customer <cust@gmail.com>"
    m_cust["To"] = "agent@gmail.com"
    m_cust["Subject"] = "Re: Payment reminder: INV-101"
    m_cust["Message-ID"] = "<reply-1@gmail.com>"
    m_cust["In-Reply-To"] = "<m1@gmail.com>"
    m_cust.set_content("Paid via NEFT.\nOn Fri wrote:\n> old")
    m_cust.add_alternative("<p>Paid via NEFT.</p>", subtype="html")

    raw_map = {b"1": m_self.as_bytes(), b"2": m_cust.as_bytes()}

    class FakeIMAP:
        def __init__(self, *_a, **_kw): pass
        def login(self, *_a): pass
        def select(self, *_a): pass
        def search(self, *_a): return ("OK", [b"1 2"])
        def fetch(self, num, *_a): return ("OK", [(b"RFC822", raw_map[num])])
        def store(self, *_a): pass
        def close(self): pass
        def logout(self): pass

    monkeypatch.setattr(email_service.imaplib, "IMAP4_SSL", FakeIMAP)
    fetched = email_service.fetch_unseen_emails_sync()
    assert len(fetched) == 1
    assert fetched[0].from_email == "cust@gmail.com"
    assert fetched[0].body == "Paid via NEFT."


def test_matching_dedupe_and_unmatched_paths(client):
    # Unmatched email
    u = post_reply(client, body="Hello?", from_email="unknown@nowhere.com", subject="Random")
    assert u["status"] == "unmatched"

    # Send Step 1 on INV-101 to create an outbound thread Message-ID
    inv = get_inv(client, "INV-101")
    client.post("/api/chasing/start", json=[inv["id"]])
    client.post("/api/chasing/tick")
    out_mid = get_detail(client, inv["id"])["messages"][0]["message_id"]

    # Match via In-Reply-To header even when From is a generic shared Gmail
    r1 = post_reply(
        client,
        body="Noted.",
        from_email="shared.personal@gmail.com",
        subject="Re: Reminder",
        message_id="<inbound-dedupe-1@gmail.com>",
        in_reply_to=out_mid,
    )
    assert r1["status"] == "processed" and "thread header" in r1["match_note"]

    # Duplicate Message-ID is skipped
    r_dup = post_reply(
        client,
        body="Noted.",
        from_email="shared.personal@gmail.com",
        subject="Re: Reminder",
        message_id="<inbound-dedupe-1@gmail.com>",
    )
    assert r_dup["status"] == "duplicate"

    # Match via invoice number in body (no hint, unknown sender)
    r2 = post_reply(client, body="Will pay INV-103 by Friday.", from_email="other@gmail.com", subject="Payment")
    assert r2["status"] == "processed" and "INV-103" in r2["match_note"]

    # Match via sender email fallback
    r3 = post_reply(client, body="Noted.", from_email="ap.mehtalogistics@example.com", subject="Re: hello")
    assert r3["status"] == "processed" and "sender email" in r3["match_note"]


@pytest.mark.parametrize(
    "body,expected_cat",
    [
        ("I am out of office until Jan 2.", "ooo"),
        ("This is an automated response. Ticket number EJM-1.", "auto_reply"),
        ("Can you resend the invoice copy?", "resend_invoice"),
        ("Unsubscribe", "opt_out"),
        ("Please send to our new AP email: x@y.com", "new_contact"),
        ("Can we get 15 more days?", "extension_request"),
        ("Forwarding to our finance team.", "forwarded"),
        ("Ok", "ack"),
    ],
)
def test_heuristic_other_categories(client, body, expected_cat):
    inv = get_inv(client, "INV-108")
    post_reply(client, body=body, customer_name="Mehta Logistics", invoice_no="INV-108")
    assert expected_cat in get_detail(client, inv["id"])["invoice"]["tags"]


def test_two_tier_cascade_multi_invoice_and_precedents(client, monkeypatch):
    calls: list[str] = []

    # 1. Seed a human precedent (with cosine embedding)
    monkeypatch.setattr(classifier, "compute_embedding_safe", lambda text: [1.0, 0.0] if "2,00,000" in text else [0.9, 0.1])
    inv121 = get_inv(client, "INV-121")
    post_reply(
        client,
        body="Paid Rs 2,00,000 today. Balance will follow by month end.",
        customer_name="Nilgiri Tea Estates",
        invoice_no="INV-121",
    )
    assert client.post(f"/api/invoices/{inv121['id']}/action", json={"action": "approve_review", "note": "Verify partial first"}).status_code == 200

    # 2. Tier 1 returns low confidence -> escalates to Tier 2 with retrieved precedents & resolves multi-invoice
    def fake_gemini(prompt: str, model_name: str | None = None):
        calls.append(model_name or "")
        if model_name == settings.gemini_model:
            return make_extraction(make_action("INV-109", "promise_to_pay", confidence=0.55))
        assert "SIMILAR PAST HUMAN DECISIONS" in prompt
        return make_extraction(
            make_action("INV-109", "promise_to_pay", confidence=0.95),
            make_action("INV-110", "promise_to_pay", confidence=0.95),
            make_action("INV-111", "promise_to_pay", confidence=0.95),
        )

    monkeypatch.setattr(classifier, "_classify_with_gemini", fake_gemini)
    res = post_reply(
        client,
        body="All three invoices approved, paying Rs 2,00,000+ on 5th Jan.",
        customer_name="Shree Balaji Polymers",
    )
    assert res["model_tier"] == "tier2_complex"
    assert calls == [settings.gemini_model, settings.gemini_complex_model]
    assert len(res["applied"]) == 3

    # 2b. Tier 2 fails -> keeps Tier 1 result cleanly
    def fake_tier2_fail(prompt: str, model_name: str | None = None):
        if model_name == settings.gemini_complex_model:
            raise RuntimeError("Tier 2 timeout")
        return make_extraction(make_action("INV-106", "dispute", confidence=0.6))

    monkeypatch.setattr(classifier, "_classify_with_gemini", fake_tier2_fail)
    res_t2_fail = post_reply(client, body="Rate mismatch on INV-106", customer_name="Deccan Agro Exports", invoice_no="INV-106")
    assert res_t2_fail["model_tier"] == "tier1_fast"

    # 3. Tier 1 raises exception -> gracefully falls back to heuristic
    monkeypatch.setattr(classifier, "_classify_with_gemini", lambda *_: (_ for _ in ()).throw(RuntimeError("API 503")))
    res_err = post_reply(client, body="Will pay INV-104 on 30th.", customer_name="Patel Packaging", invoice_no="INV-104")
    assert res_err["status"] == "processed" and res_err["model_tier"] == "fallback"

    # 4. LLM returns invalid invoice number -> no_invoice_match
    monkeypatch.setattr(classifier, "_classify_with_gemini", lambda *_: make_extraction(make_action("INV-999", "other")))
    res_nomatch = post_reply(client, body="Hello", customer_name="Patel Packaging")
    assert res_nomatch["status"] == "no_invoice_match"

    # 5. Cosine & Jaccard helpers edge cases
    assert classifier._cosine_similarity([], []) == 0.0
    assert classifier._cosine_similarity([0.0], [1.0]) == 0.0
    assert classifier._token_jaccard("", "abc") == 0.0
    with db_session() as conn:
        monkeypatch.setattr(classifier, "compute_embedding_safe", lambda _: None)
        precs = classifier.find_similar_precedents(conn, "Paid Rs 2,00,000 today balance", top_k=3)
        assert len(precs) == 1


def test_gemini_client_wrapper_and_embeddings_mocked(monkeypatch):
    class FakeResp:
        def __init__(self, parsed=None, text=None, emb=None):
            self.parsed = parsed
            self.text = text
            self.embeddings = emb

    class FakeModels:
        def __init__(self, mode="parsed"):
            self.mode = mode

        def generate_content(self, **_kw):
            payload = make_extraction(make_action("INV-101", "promise_to_pay"))
            if self.mode == "parsed":
                return FakeResp(parsed=payload)
            if self.mode == "text":
                return FakeResp(text=payload.model_dump_json())
            return FakeResp()

        def embed_content(self, **_kw):
            if self.mode == "err":
                raise RuntimeError("embed failed")
            return FakeResp(emb=[type("E", (), {"values": [0.1, 0.2, 0.3]})()])

    class FakeClient:
        def __init__(self, mode="parsed"):
            self.models = FakeModels(mode)

    for mode in ("parsed", "text", "empty"):
        monkeypatch.setattr(classifier, "_get_genai_client", lambda m=mode: FakeClient(m))
        out = classifier._classify_with_gemini("prompt", "gemini-3.5-flash-lite")
        assert (out is not None) == (mode != "empty")

    monkeypatch.setattr(classifier, "_get_genai_client", lambda: FakeClient("parsed"))
    assert classifier.compute_embedding_safe("hello") == [0.1, 0.2, 0.3]
    monkeypatch.setattr(classifier, "_get_genai_client", lambda: FakeClient("err"))
    assert classifier.compute_embedding_safe("hello") is None
