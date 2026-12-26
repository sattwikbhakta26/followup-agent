from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any

from .config import settings
from .db import db_session, log_activity, utc_now_iso


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def load_playbook() -> list[dict[str, Any]]:
    path = Path(settings.playbook_json_path)
    if not path.is_absolute():
        path = (Path(__file__).resolve().parents[1] / path).resolve()
    data = json.loads(path.read_text(encoding="utf-8"))
    steps = sorted(data.get("steps", []), key=lambda s: int(s["step"]))
    return steps


def resolve_customer_email(contact_email: str, test_email: str | None, customer_name: str) -> str:
    if test_email and test_email.strip():
        return test_email.strip()
    override = settings.test_customer_email_override.strip()
    if override:
        if "{slug}" in override:
            return override.replace("{slug}", slugify(customer_name))
        return override
    return contact_email


def seed_from_csv(force_reset: bool = False) -> dict[str, int]:
    csv_path = Path(settings.invoices_csv_path)
    if not csv_path.is_absolute():
        csv_path = (Path(__file__).resolve().parents[1] / csv_path).resolve()

    customers_created = 0
    invoices_created = 0
    now = utc_now_iso()

    with db_session() as conn:
        if force_reset:
            conn.executescript(
                """
                DELETE FROM invoice_messages;
                DELETE FROM outbox_sends;
                DELETE FROM activity_log;
                DELETE FROM human_precedents;
                DELETE FROM messages;
                DELETE FROM invoices;
                DELETE FROM customers;
                """
            )

        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                cust_name = row["customer"].strip()
                contact_name = row["contact_name"].strip()
                contact_email = row["contact_email"].strip()
                invoice_no = row["invoice_no"].strip()
                invoice_date = row["invoice_date"].strip()
                due_date = row["due_date"].strip()
                amount_inr = int(row["amount_inr"].strip())

                existing_cust = conn.execute(
                    "SELECT id FROM customers WHERE name = ?", (cust_name,)
                ).fetchone()
                if existing_cust:
                    customer_id = int(existing_cust["id"])
                else:
                    cur = conn.execute(
                        """
                        INSERT INTO customers (name, contact_name, contact_email, test_email, created_at)
                        VALUES (?, ?, ?, NULL, ?)
                        """,
                        (cust_name, contact_name, contact_email, now),
                    )
                    customer_id = int(cur.lastrowid)
                    customers_created += 1

                existing_inv = conn.execute(
                    "SELECT id FROM invoices WHERE invoice_no = ?", (invoice_no,)
                ).fetchone()
                if not existing_inv:
                    cur = conn.execute(
                        """
                        INSERT INTO invoices (
                            invoice_no, customer_id, invoice_date, due_date, amount_inr,
                            status, chase_cycle, current_step, tags_json, updated_at
                        ) VALUES (?, ?, ?, ?, ?, 'pending', 0, 0, '[]', ?)
                        """,
                        (invoice_no, customer_id, invoice_date, due_date, amount_inr, now),
                    )
                    inv_id = int(cur.lastrowid)
                    log_activity(
                        conn,
                        invoice_id=inv_id,
                        actor="system",
                        event_type="invoice_loaded",
                        to_status="pending",
                        reason=f"Loaded overdue invoice {invoice_no} (Rs {amount_inr:,}, due {due_date}) from invoices.csv",
                    )
                    invoices_created += 1

    return {
        "customers_created": customers_created,
        "invoices_created": invoices_created,
    }
