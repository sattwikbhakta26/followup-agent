from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field, field_validator


InvoiceStatus = Literal[
    "pending",
    "chasing",
    "promised",
    "needs_attention",
    "paid",
    "closed",
]

AttentionReason = Literal[
    "says_paid",
    "dispute",
    "promise_date_passed",
    "no_reply",
    "needs_review",
    "delivery_failed",
]

ReplyIntent = Literal[
    "promise_to_pay",
    "dispute",
    "says_paid",
    "other",
]

OtherCategory = Literal[
    "ooo",
    "auto_reply",
    "resend_invoice",
    "opt_out",
    "new_contact",
    "extension_request",
    "forwarded",
    "ack",
]


class ExtractedInvoiceAction(BaseModel):
    invoice_no: str = Field(..., description="Exact invoice number like INV-101")
    intent: ReplyIntent
    confidence: float = Field(..., ge=0.0, le=1.0)
    is_overlapping: bool = Field(
        default=False,
        description="True when reply mixes multiple intents for this invoice (e.g. partial paid + promise, or dispute + conditional promise)",
    )
    promised_date: str | None = Field(
        default=None, description="ISO date YYYY-MM-DD if a payment date is promised"
    )
    promised_amount: int | None = Field(
        default=None, description="Promised amount in INR (integer), if specified"
    )
    claimed_paid_amount: int | None = Field(
        default=None, description="Amount customer claims to have paid in INR"
    )
    utr_or_ref: str | None = Field(
        default=None, description="Payment reference / UTR / transaction ID if mentioned"
    )
    dispute_reason: str | None = Field(
        default=None, description="Clear reason if customer is disputing the invoice"
    )
    other_category: OtherCategory | None = Field(
        default=None, description="Sub-category when intent is 'other'"
    )
    summary: str = Field(..., description="One-sentence summary of what the customer said")
    reason: str = Field(..., description="Clear explanation of why this intent was chosen")

    @field_validator("promised_amount", "claimed_paid_amount", mode="before")
    @classmethod
    def coerce_amount(cls, v: Any) -> int | None:
        if v is None or v == "":
            return None
        if isinstance(v, (int, float)):
            return int(round(v))
        if isinstance(v, str):
            cleaned = (
                v.replace(",", "")
                .replace("Rs", "")
                .replace("INR", "")
                .replace("₹", "")
                .strip()
            )
            if not cleaned:
                return None
            return int(round(float(cleaned)))
        return None


class ReplyExtractionResult(BaseModel):
    customer_match_note: str = Field(
        default="",
        description="Brief explanation of how the reply was matched to customer/invoices",
    )
    actions: list[ExtractedInvoiceAction] = Field(default_factory=list)


class InvoiceQueryRequest(BaseModel):
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100)
    status: InvoiceStatus | None = None
    attention_reason: AttentionReason | None = None
    customer_id: int | None = None
    tag: str | None = None
    search: str | None = None
    min_amount: int | None = None
    max_amount: int | None = None
    sort_by: Literal[
        "invoice_no",
        "customer_name",
        "amount_inr",
        "due_date",
        "status",
        "next_action_at",
        "updated_at",
    ] = "invoice_no"
    sort_dir: Literal["asc", "desc"] = "asc"


class InvoiceSummary(BaseModel):
    id: int
    invoice_no: str
    customer_id: int
    customer_name: str
    contact_name: str
    contact_email: str
    effective_email: str
    invoice_date: str
    due_date: str
    amount_inr: int
    status: InvoiceStatus
    attention_reason: AttentionReason | None = None
    chase_cycle: int
    current_step: int
    next_action_at: int | None = None
    promised_date: str | None = None
    promised_amount: int | None = None
    claimed_paid_amount: int | None = None
    claimed_paid_utr: str | None = None
    paid_amount: int = 0
    remaining_amount: int = 0
    paid_claim_count: int = 0
    dispute_reason: str | None = None
    pending_review: dict[str, Any] | None = None
    tags: list[str] = Field(default_factory=list)
    last_reply_summary: str | None = None
    last_reply_at: str | None = None
    closed_note: str | None = None
    updated_at: str


class PaginatedInvoicesResponse(BaseModel):
    items: list[InvoiceSummary]
    total: int
    page: int
    page_size: int
    total_pages: int
    counts: dict[str, int]


class HumanActionRequest(BaseModel):
    action: Literal[
        "confirm_paid",
        "confirm_partial_paid",
        "not_received",
        "resolve_dispute",
        "resume_chasing",
        "close",
        "approve_review",
        "override_review",
    ]
    note: str | None = None
    confirmed_amount: int | None = Field(default=None, ge=1)
    # Fields used when action == "override_review"
    override_intent: ReplyIntent | None = None
    promised_date: str | None = None
    promised_amount: int | None = None
    dispute_reason: str | None = None


class InboundEmailPayload(BaseModel):
    from_email: str
    to_email: str | None = None
    subject: str
    body: str
    message_id: str | None = None
    in_reply_to: str | None = None
    references: str | None = None
    # Optional hint when simulating from UI
    customer_name: str | None = None
    invoice_no: str | None = None


class CustomerEmailOverrideRequest(BaseModel):
    test_email: str | None = None


class SettingsUpdateRequest(BaseModel):
    ms_per_day: int | None = Field(default=None, ge=1000, le=86_400_000)
    final_wait_days: int | None = Field(default=None, ge=1, le=30)
    confidence_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    email_dry_run: bool | None = None
    test_customer_email_override: str | None = None
