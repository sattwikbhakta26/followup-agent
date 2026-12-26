from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .config import settings


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def utc_now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS customers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    contact_name TEXT NOT NULL,
    contact_email TEXT NOT NULL,
    test_email TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_no TEXT NOT NULL UNIQUE,
    customer_id INTEGER NOT NULL REFERENCES customers(id),
    invoice_date TEXT NOT NULL,
    due_date TEXT NOT NULL,
    amount_inr INTEGER NOT NULL,

    status TEXT NOT NULL DEFAULT 'pending',
    attention_reason TEXT,
    chase_cycle INTEGER NOT NULL DEFAULT 0,
    current_step INTEGER NOT NULL DEFAULT 0,
    next_action_at INTEGER,

    promised_date TEXT,
    promised_amount INTEGER,
    claimed_paid_amount INTEGER,
    claimed_paid_utr TEXT,
    paid_amount INTEGER NOT NULL DEFAULT 0,
    paid_claim_count INTEGER NOT NULL DEFAULT 0,
    dispute_reason TEXT,

    pending_review_json TEXT,
    tags_json TEXT NOT NULL DEFAULT '[]',
    last_reply_summary TEXT,
    last_reply_at TEXT,
    closed_note TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_invoices_next_action ON invoices(status, next_action_at);
CREATE INDEX IF NOT EXISTS idx_invoices_customer ON invoices(customer_id);
CREATE INDEX IF NOT EXISTS idx_invoices_status ON invoices(status);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER REFERENCES customers(id),
    direction TEXT NOT NULL,
    message_id TEXT UNIQUE,
    in_reply_to TEXT,
    references_header TEXT,
    from_email TEXT NOT NULL,
    to_email TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    llm_output_json TEXT,
    confidence REAL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_customer ON messages(customer_id, created_at DESC);

CREATE TABLE IF NOT EXISTS invoice_messages (
    invoice_id INTEGER NOT NULL REFERENCES invoices(id),
    message_id INTEGER NOT NULL REFERENCES messages(id),
    PRIMARY KEY (invoice_id, message_id)
);

CREATE TABLE IF NOT EXISTS outbox_sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id),
    chase_cycle INTEGER NOT NULL,
    playbook_step INTEGER NOT NULL,
    message_id TEXT,
    status TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 1,
    error TEXT,
    sent_at TEXT,
    UNIQUE(invoice_id, chase_cycle, playbook_step)
);

CREATE TABLE IF NOT EXISTS activity_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id INTEGER REFERENCES invoices(id),
    actor TEXT NOT NULL,
    event_type TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT,
    reason TEXT NOT NULL,
    metadata_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_activity_created ON activity_log(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_activity_invoice ON activity_log(invoice_id, created_at DESC);

CREATE TABLE IF NOT EXISTS human_precedents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id INTEGER REFERENCES invoices(id),
    reply_text TEXT NOT NULL,
    agent_suggestion_json TEXT,
    chosen_intent TEXT NOT NULL,
    human_reason TEXT,
    embedding_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key TEXT PRIMARY KEY,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def get_db_path() -> Path:
    path = Path(settings.database_path)
    if not path.is_absolute():
        path = (Path(__file__).resolve().parents[1] / path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(get_db_path()), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


@contextmanager
def db_session() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with db_session() as conn:
        conn.executescript(SCHEMA_SQL)


def log_activity(
    conn: sqlite3.Connection,
    *,
    invoice_id: int | None,
    actor: str,
    event_type: str,
    reason: str,
    from_status: str | None = None,
    to_status: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO activity_log (
            invoice_id, actor, event_type, from_status, to_status, reason, metadata_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            invoice_id,
            actor,
            event_type,
            from_status,
            to_status,
            reason,
            json.dumps(metadata) if metadata is not None else None,
            utc_now_iso(),
        ),
    )
    return int(cur.lastrowid)


def parse_json_col(val: str | None, default: Any = None) -> Any:
    if not val:
        return default
    try:
        return json.loads(val)
    except json.JSONDecodeError:
        return default
