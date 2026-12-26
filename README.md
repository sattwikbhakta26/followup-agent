# Follow-Up Agent

An autonomous, human-in-the-loop Accounts Receivable (AR) follow-up agent that chases overdue invoices by email on a durable schedule, classifies messy customer replies using a 2-tier Gemini + Pydantic pipeline, and hands off only genuine decisions to a minimalistic Workspace UI.

---

## Quick Start

### Prerequisites
- **Python 3.12+**
- **Node.js 20+**
- A **Google Gemini API key** ([Google AI Studio](https://aistudio.google.com/apikey))
- *(For real email sending/receiving)* A dedicated **Gmail account with 2-Step Verification + App Password** for the agent inbox, and a second Gmail inbox to act as the test customer inbox.

### 1. Configure Environment
Copy `.env.example` to `.env` in the repo root and fill in your values:

```env
# Scale 1 playbook day -> 15s (or 60000 for 60s) so Day 0 -> Day 3 -> Day 7 runs in minutes
MS_PER_DAY=15000
FINAL_WAIT_DAYS=3
CONFIDENCE_THRESHOLD=0.75

# Gmail SMTP + IMAP (set EMAIL_DRY_RUN=true to test without sending real emails)
EMAIL_DRY_RUN=false
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
IMAP_HOST=imap.gmail.com
IMAP_PORT=993
GMAIL_USER=your.agent.inbox@gmail.com
GMAIL_APP_PASSWORD=your16charapppassword
# Routes all 20 placeholder @example.com customers to your test inbox (supports {slug} plus-addressing)
TEST_CUSTOMER_EMAIL_OVERRIDE=your.test.inbox+{slug}@gmail.com
IMAP_POLL_SECONDS=20

# Gemini 2-tier cascade
GEMINI_API_KEY=your-gemini-api-key
GEMINI_MODEL=gemini-3.5-flash-lite
GEMINI_COMPLEX_MODEL=gemini-3-flash-preview
GEMINI_EMBEDDING_MODEL=gemini-embedding-001
```

### 2. Start Backend (FastAPI + SQLite)
**Windows (PowerShell):**
```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\uvicorn.exe app.main:app --reload --host 127.0.0.1 --port 8000 --timeout-graceful-shutdown 2
```
**macOS / Linux:**
```bash
cd backend
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --reload --host 127.0.0.1 --port 8000 --timeout-graceful-shutdown 2
```
On first boot, the backend automatically initializes SQLite (WAL mode) and seeds the 20 customers and 43 overdue invoices from `invoices.csv`.

### 3. Start Frontend (React + Vite)
In a second terminal:
```powershell
cd frontend
npm install
npm run dev
```
Open **http://localhost:5173/**.

### 4. Run Automated Tests
```bash
# Backend (43 unit + E2E lifecycle tests)
cd backend
# Windows PowerShell: $env:PYTHONPATH="."; .\.venv\Scripts\pytest.exe -v
PYTHONPATH=. .venv/bin/pytest -v

# Frontend TypeScript + production bundle check
cd frontend
npm run build
```

---

## How It Works

### Design Principle: Deterministic Orchestration + Bounded LLM Judgment
No autonomous ReAct / tool-calling loop touches email sending or timers.
- **Deterministic code** owns the invoice state machine, durable timers, playbook templates (`playbook.json`), idempotency locks, and human workspace actions.
- **Structured LLM calls (Gemini + Pydantic)** own only unstructured reply understanding: matching multi-invoice / cross-thread replies, Hinglish, relative dates, partial payments, disputes, and noise.

### Architecture Overview

```mermaid
flowchart LR
    UI["Workspace UI (React/Vite)\nNeeds Attention / All Invoices / Activity"] <-->|"REST + QUERY + SSE"| API["FastAPI Backend"]
    Inbound["Inbound Email\n(Persistent Gmail IMAP + Webhook)"] --> Classifier["2-Tier Gemini + Pydantic\n+ Human Precedents"]
    Classifier --> Engine["State Machine +\nSingle-Alarm Scheduler"]
    API --> Engine
    Engine <--> DB["SQLite (WAL Mode)\nSingle Source of Truth"]
    Engine --> Outbox["Gmail SMTP Sender\n(playbook.json + RFC Threading)"]
```

### Key Building Blocks

1. **Durable Single-Alarm Scheduler (`backend/app/engine.py`)**
   - Instead of in-memory `setTimeout`s per invoice or blind polling, each invoice stores its wake-up timestamp (`next_action_at`) in SQLite.
   - `SingleAlarmScheduler` queries `MIN(next_action_at)` and arms **one** `asyncio` wake-up timer, waking immediately on `reschedule()` whenever an invoice changes and automatically catching missed deadlines on restart.
   - Commits **one invoice per transaction** so UI actions and `/api/reset` stay responsive even during multi-invoice sends.

2. **3-Tier Escalation Ladder (`backend/app/classifier.py`)**
   - **Customer & Thread Matching:** Deterministically matches via `In-Reply-To` / `References` headers first (so Gmail `+alias` stripping never breaks matching), then invoice numbers in subject/body, then sender email, and passes **all open invoices + recent thread history** for that customer to the LLM.
   - **Tier 1 (Fast):** `gemini-3.5-flash-lite` with zero-default Pydantic JSON schema handles straightforward replies (*UTR*, *dispute*, *promise*, *Hinglish*, *multi-invoice*, *subset-sum*, *OOO/ack*). Includes automatic transient `503`/`429` retry + fallback.
   - **Tier 2 (Complex + Precedents):** Triggered **only** when Tier 1 returns `confidence < 0.75`, `is_overlapping = true`, or fails to match an invoice. Queries past human-verified resolutions from `human_precedents` (cosine similarity over `gemini-embedding-001` vectors) and re-evaluates with `gemini-3-flash-preview`. Duplicate actions targeting the same `invoice_no` in one email are merged so no extracted fields are lost.
   - **Tier 3 (Human `Needs review`):** If still low-confidence or overlapping (e.g., partial payment today + balance promise), chasing pauses and the card lands in **Needs attention (`Needs review`)** with the agent's suggestion, reasoning, and similar past human decisions for 1-click **Approve** or **Override** (saving the new human precedent).

3. **3-Layer Idempotency & Fault Tolerance**
   - **Outbound emails:** `outbox_sends` enforces `UNIQUE(invoice_id, chase_cycle, playbook_step)` so restarts or concurrent ticks never double-send.
   - **Inbound emails:** `messages.message_id UNIQUE` prevents duplicate processing across IMAP reconnects or webhook retries.
   - **Frontend human actions:** `POST /api/invoices/{id}/action` accepts a Stripe-style `Idempotency-Key` header stored transactionally in `idempotency_keys` (preventing double partial-payment deductions or double `chase_cycle` increments on retries).
   - **Per-invoice retries vs. Global SMTP outage:** Permanent recipient bounces (`SMTPRecipientsRefused`) or `3` failed attempts (`30s → 2m → 5m` backoff) hand off that invoice to **Needs attention (`Delivery failed`)**. Provider-wide/network failures trip `SmtpCircuitBreaker` after `3` consecutive errors, pausing outbound sends with one top banner (**Resume SMTP**) instead of flooding **Needs attention**.

4. **Workspace UI & API (`frontend/src/`, `backend/app/main.py`)**
   - **Paginated Invoice Query:** Supports both `POST /api/invoices/query` and HTTP `QUERY /api/invoices` with filtering (`status`, `attention_reason`, `search`, `min_amount`, `max_amount`, `tag`), sorting, and pagination.
   - **Tabular View + Slide-Over Detail Sidebar:** Clicking any invoice row opens a right-hand drawer showing all invoice fields, remaining balance (`paid_amount` / `remaining_amount`), repeat-claim badges (`Repeat ×2`), human action controls (including **Confirm partial & track balance** and single-invoice **Start chasing this invoice**), full email thread, and invoice-level activity.
   - **Real-Time SSE Push (`GET /api/events`):** Updates the UI immediately on state changes with zero idle polling noise.
   - **Simulate Reply Modal:** Replays any of the 41 entries from `sample_replies.md` (or custom text) through `POST /api/webhooks/inbound-email`.

---

## Scaling to Production
- **Email Ingress:** Local dev uses a single persistent Gmail IMAP session (`PersistentImapClient`) so no public URL is required. In production (e.g., AWS SES + SNS, Postmark, or Resend), inbound webhooks post directly to the existing `POST /api/webhooks/inbound-email` endpoint.
- **Database & Workers:** Swap SQLite for **PostgreSQL** (`SELECT ... FOR UPDATE SKIP LOCKED` across stateless worker replicas, committing `'sending'` before SMTP I/O) and move in-memory cosine similarity over `human_precedents` to **`pgvector`**.
