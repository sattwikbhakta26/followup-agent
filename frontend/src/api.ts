export type InvoiceStatus =
  | "pending"
  | "chasing"
  | "promised"
  | "needs_attention"
  | "paid"
  | "closed";

export type AttentionReason =
  | "says_paid"
  | "dispute"
  | "promise_date_passed"
  | "no_reply"
  | "needs_review"
  | "delivery_failed";

export type ReplyIntent = "promise_to_pay" | "dispute" | "says_paid" | "other";

export interface InvoiceSummary {
  id: number;
  invoice_no: string;
  customer_id: number;
  customer_name: string;
  contact_name: string;
  contact_email: string;
  effective_email: string;
  invoice_date: string;
  due_date: string;
  amount_inr: number;
  status: InvoiceStatus;
  attention_reason: AttentionReason | null;
  chase_cycle: number;
  current_step: number;
  next_action_at: number | null;
  promised_date: string | null;
  promised_amount: number | null;
  claimed_paid_amount: number | null;
  claimed_paid_utr: string | null;
  paid_amount: number;
  remaining_amount: number;
  paid_claim_count: number;
  dispute_reason: string | null;
  pending_review: {
    suggested_action?: {
      intent: ReplyIntent;
      confidence: number;
      is_overlapping: boolean;
      promised_date?: string | null;
      promised_amount?: number | null;
      dispute_reason?: string | null;
      summary: string;
      reason: string;
    };
    flagged_reason?: string;
    similar_precedents?: Array<{
      id: number;
      reply_text: string;
      chosen_intent: string;
      human_reason: string;
      similarity: number;
    }>;
  } | null;
  tags: string[];
  last_reply_summary: string | null;
  last_reply_at: string | null;
  closed_note: string | null;
  updated_at: string;
}

export interface PaginatedInvoices {
  items: InvoiceSummary[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
  counts: Record<string, number>;
}

export interface InvoiceMessage {
  id: number;
  direction: "outbound" | "inbound";
  message_id: string | null;
  from_email: string;
  to_email: string;
  subject: string;
  body: string;
  confidence: number | null;
  created_at: string;
}

export interface ActivityItem {
  id: number;
  invoice_id: number | null;
  invoice_no?: string | null;
  customer_name?: string | null;
  actor: string;
  event_type: string;
  from_status: string | null;
  to_status: string | null;
  reason: string;
  metadata?: Record<string, unknown> | null;
  created_at: string;
}

export interface InvoiceDetail {
  invoice: InvoiceSummary;
  messages: InvoiceMessage[];
  activity: ActivityItem[];
}

export interface SampleReply {
  id: number;
  customer: string;
  invoices: string[];
  body: string;
}

export interface SettingsInfo {
  ms_per_day: number;
  final_wait_days: number;
  confidence_threshold: number;
  email_dry_run: boolean;
  gmail_configured: boolean;
  gmail_user: string;
  test_customer_email_override: string;
  gemini_configured: boolean;
  gemini_model: string;
  gemini_complex_model: string;
  next_wake_at: number | null;
  smtp_circuit?: {
    is_open: boolean;
    consecutive_failures: number;
    threshold: number;
    opened_at: string | null;
    last_error: string | null;
  };
}

export interface InvoiceQueryPayload {
  page: number;
  page_size: number;
  status?: InvoiceStatus | null;
  attention_reason?: AttentionReason | null;
  search?: string | null;
  min_amount?: number | null;
  max_amount?: number | null;
  sort_by?: string;
  sort_dir?: "asc" | "desc";
}

async function request<T>(url: string, options?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(options?.headers || {}) },
    ...options,
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `HTTP ${res.status}`);
  }
  return res.json() as Promise<T>;
}

export const api = {
  queryInvoices: (payload: InvoiceQueryPayload) =>
    request<PaginatedInvoices>("/api/invoices/query", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  getInvoiceDetail: (id: number) => request<InvoiceDetail>(`/api/invoices/${id}`),

  runHumanAction: (
    id: number,
    body: {
      action:
        | "confirm_paid"
        | "confirm_partial_paid"
        | "not_received"
        | "resolve_dispute"
        | "resume_chasing"
        | "close"
        | "approve_review"
        | "override_review";
      note?: string;
      confirmed_amount?: number;
      override_intent?: ReplyIntent;
      promised_date?: string;
      promised_amount?: number;
      dispute_reason?: string;
    },
    idempotencyKey?: string
  ) =>
    request<{ status: string; idempotent_replay?: boolean }>(`/api/invoices/${id}/action`, {
      method: "POST",
      headers: {
        "Idempotency-Key":
          idempotencyKey ||
          (typeof crypto !== "undefined" && "randomUUID" in crypto
            ? crypto.randomUUID()
            : `req-${Date.now()}-${Math.random().toString(36).slice(2)}`),
      },
      body: JSON.stringify(body),
    }),

  startChasing: (invoiceIds?: number[]) =>
    request<{ started: number }>("/api/chasing/start", {
      method: "POST",
      body: invoiceIds ? JSON.stringify(invoiceIds) : undefined,
    }),
  manualTick: () => request<{ emails_sent: number; escalated: number }>("/api/chasing/tick", { method: "POST" }),
  resetSmtpCircuit: () => request<{ ok: boolean }>("/api/smtp/reset-circuit", { method: "POST" }),
  resetWorkspace: () => request<{ invoices_created: number }>("/api/reset", { method: "POST" }),

  simulateReply: (payload: {
    from_email: string;
    subject: string;
    body: string;
    customer_name?: string;
    invoice_no?: string;
  }) =>
    request<Record<string, unknown>>("/api/webhooks/inbound-email", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  getActivity: (page = 1, pageSize = 50, actor?: string) => {
    const params = new URLSearchParams({ page: String(page), page_size: String(pageSize) });
    if (actor) params.set("actor", actor);
    return request<{ items: ActivityItem[]; total: number; page: number; total_pages: number }>(
      `/api/activity?${params.toString()}`
    );
  },

  getSettings: () => request<SettingsInfo>("/api/settings"),
  updateSettings: (payload: Partial<SettingsInfo>) =>
    request<SettingsInfo>("/api/settings", {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),

  getSampleReplies: () => request<{ items: SampleReply[] }>("/api/sample-replies"),
};
