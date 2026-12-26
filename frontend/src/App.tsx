import React, { useCallback, useEffect, useState } from "react";
import {
  ActivityItem,
  api,
  AttentionReason,
  InvoiceDetail,
  InvoiceStatus,
  PaginatedInvoices,
  SettingsInfo,
} from "./api";
import { InvoiceSidebar } from "./components/InvoiceSidebar";
import { SimulateReplyModal } from "./components/SimulateReplyModal";

type Tab = "needs_attention" | "all_invoices" | "activity";

const ATTENTION_LABEL: Record<string, string> = {
  says_paid: "Says paid",
  dispute: "Dispute",
  promise_date_passed: "Promise date passed",
  no_reply: "No reply",
  needs_review: "Needs review",
  delivery_failed: "Delivery failed",
};

export default function App() {
  const [tab, setTab] = useState<Tab>("needs_attention");
  const [settings, setSettings] = useState<SettingsInfo | null>(null);
  const [toast, setToast] = useState<string | null>(null);

  // Paginated query state
  const [data, setData] = useState<PaginatedInvoices | null>(null);
  const [page, setPage] = useState(1);
  const [pageSize] = useState(15);
  const [statusFilter, setStatusFilter] = useState<InvoiceStatus | "">("");
  const [reasonFilter, setReasonFilter] = useState<AttentionReason | "">("");
  const [search, setSearch] = useState("");
  const [sortBy, setSortBy] = useState("invoice_no");
  const [sortDir, setSortDir] = useState<"asc" | "desc">("asc");

  // Activity tab state
  const [activity, setActivity] = useState<ActivityItem[]>([]);
  const [activityActor, setActivityActor] = useState("");

  // Sidebar drawer state
  const [selectedInvoiceId, setSelectedInvoiceId] = useState<number | null>(null);
  const [detail, setDetail] = useState<InvoiceDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  // Modals
  const [simOpen, setSimOpen] = useState(false);

  const showToast = (msg: string) => {
    setToast(msg);
    setTimeout(() => setToast(null), 3000);
  };

  const loadSettings = useCallback(async () => {
    try {
      setSettings(await api.getSettings());
    } catch {
      // ignore on initial boot
    }
  }, []);

  const loadInvoices = useCallback(async () => {
    try {
      const effectiveStatus =
        tab === "needs_attention" ? "needs_attention" : statusFilter || null;
      const res = await api.queryInvoices({
        page,
        page_size: pageSize,
        status: effectiveStatus,
        attention_reason: reasonFilter || null,
        search: search.trim() || null,
        sort_by: sortBy,
        sort_dir: sortDir,
      });
      setData(res);
    } catch {
      // ignore transient errors
    }
  }, [tab, page, pageSize, statusFilter, reasonFilter, search, sortBy, sortDir]);

  const loadActivity = useCallback(async () => {
    try {
      const res = await api.getActivity(1, 80, activityActor || undefined);
      setActivity(res.items);
    } catch {
      // ignore
    }
  }, [activityActor]);

  const loadDetail = useCallback(async (id: number) => {
    setDetailLoading(true);
    try {
      setDetail(await api.getInvoiceDetail(id));
    } finally {
      setDetailLoading(false);
    }
  }, []);

  useEffect(() => {
    loadSettings();
  }, [loadSettings]);

  useEffect(() => {
    if (tab === "activity") {
      loadActivity();
    } else {
      loadInvoices();
    }
  }, [tab, loadInvoices, loadActivity]);

  // Server-Sent Events (SSE): refresh only when backend pushes a real state change
  useEffect(() => {
    const es = new EventSource("/api/events");
    es.onmessage = () => {
      loadSettings();
      if (tab === "activity") {
        loadActivity();
      } else {
        loadInvoices();
      }
      if (selectedInvoiceId) {
        api.getInvoiceDetail(selectedInvoiceId).then(setDetail).catch(() => {});
      }
    };
    return () => es.close();
  }, [tab, loadInvoices, loadActivity, loadSettings, selectedInvoiceId]);

  const openInvoice = (id: number) => {
    setSelectedInvoiceId(id);
    loadDetail(id);
  };

  const closeInvoice = () => {
    setSelectedInvoiceId(null);
    setDetail(null);
  };

  const refreshAll = async (msg?: string) => {
    if (msg) showToast(msg);
    await Promise.all([loadInvoices(), loadActivity(), loadSettings()]);
    if (selectedInvoiceId) {
      await loadDetail(selectedInvoiceId);
    }
  };

  const handleStartChasing = async () => {
    const pendingCount = data?.counts?.pending ?? 0;
    if (
      !confirm(
        `Start chasing ALL ${pendingCount} pending invoice(s)?${
          settings?.email_dry_run ? "" : "\n\nLive Gmail SMTP is ON — this will send real emails for every pending invoice."
        }`
      )
    ) {
      return;
    }
    const res = await api.startChasing();
    await refreshAll(`Started chasing ${res.started} invoice(s)`);
  };

  const handleReset = async () => {
    if (!confirm("Reset all invoices and activity back to invoices.csv?")) return;
    await api.resetWorkspace();
    closeInvoice();
    await refreshAll("Workspace reset from invoices.csv");
  };

  const needsAttentionCount = data?.counts?.needs_attention ?? 0;
  const totalCount = data?.counts?.all ?? 43;

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand">
          <h1>Follow-Up Agent</h1>
          <div className="brand-meta">
            <span>
              Email: <strong>{settings?.email_dry_run ? "Dry-Run" : "Gmail SMTP/IMAP"}</strong>
            </span>
            <span>·</span>
            <span>
              LLM:{" "}
              <strong>
                {settings?.gemini_configured
                  ? `${settings.gemini_model} → ${settings.gemini_complex_model}`
                  : "Fallback (no key)"}
              </strong>
            </span>
            <span>·</span>
            <span>
              1 day = <strong>{settings ? `${Math.round(settings.ms_per_day / 1000)}s` : "…"}</strong>
            </span>
          </div>
        </div>

        <div className="actions-bar">
          <button className="btn btn-primary" onClick={handleStartChasing}>
            Chase All Invoices
          </button>
          <button className="btn" onClick={() => setSimOpen(true)}>
            Simulate Reply
          </button>
          <button className="btn" onClick={handleReset}>
            Reset
          </button>
        </div>
      </header>

      {settings?.smtp_circuit?.is_open && (
        <div
          style={{
            marginTop: 12,
            padding: "10px 14px",
            borderRadius: 6,
            border: "1px solid #fecaca",
            background: "#fef2f2",
            color: "#991b1b",
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            gap: 12,
            fontSize: 13,
          }}
        >
          <span>
            <strong>SMTP paused (circuit breaker open):</strong>{" "}
            {settings.smtp_circuit.last_error || "Consecutive SMTP failures detected."}
          </span>
          <button
            className="btn btn-sm btn-danger"
            onClick={async () => {
              await api.resetSmtpCircuit();
              await refreshAll("SMTP circuit reset — resuming sends");
            }}
          >
            Resume SMTP
          </button>
        </div>
      )}

      <nav className="tabs">
        <button
          className={`tab ${tab === "needs_attention" ? "active" : ""}`}
          onClick={() => {
            setTab("needs_attention");
            setPage(1);
          }}
        >
          Needs attention
          <span className={`count-pill ${needsAttentionCount > 0 ? "alert" : ""}`}>
            {needsAttentionCount}
          </span>
        </button>

        <button
          className={`tab ${tab === "all_invoices" ? "active" : ""}`}
          onClick={() => {
            setTab("all_invoices");
            setPage(1);
          }}
        >
          All invoices
          <span className="count-pill">{totalCount}</span>
        </button>

        <button
          className={`tab ${tab === "activity" ? "active" : ""}`}
          onClick={() => setTab("activity")}
        >
          Activity
        </button>
      </nav>

      {tab !== "activity" ? (
        <>
          <div className="filters-row">
            <input
              className="input search"
              placeholder="Search invoice #, customer, or reply..."
              value={search}
              onChange={(e) => {
                setSearch(e.target.value);
                setPage(1);
              }}
            />

            {tab === "all_invoices" && (
              <select
                className="select"
                value={statusFilter}
                onChange={(e) => {
                  setStatusFilter(e.target.value as InvoiceStatus | "");
                  setPage(1);
                }}
              >
                <option value="">All statuses</option>
                <option value="pending">Pending</option>
                <option value="chasing">Chasing</option>
                <option value="promised">Promised</option>
                <option value="needs_attention">Needs attention</option>
                <option value="paid">Paid</option>
                <option value="closed">Closed</option>
              </select>
            )}

            <select
              className="select"
              value={reasonFilter}
              onChange={(e) => {
                setReasonFilter(e.target.value as AttentionReason | "");
                setPage(1);
              }}
            >
              <option value="">All reasons</option>
              <option value="says_paid">Says paid</option>
              <option value="dispute">Dispute</option>
              <option value="promise_date_passed">Promise date passed</option>
              <option value="no_reply">No reply</option>
              <option value="needs_review">Needs review</option>
              <option value="delivery_failed">Delivery failed</option>
            </select>

            <select
              className="select"
              value={`${sortBy}:${sortDir}`}
              onChange={(e) => {
                const [col, dir] = e.target.value.split(":");
                setSortBy(col);
                setSortDir(dir as "asc" | "desc");
              }}
            >
              <option value="invoice_no:asc">Sort: Invoice # ↑</option>
              <option value="amount_inr:desc">Sort: Amount ↓</option>
              <option value="amount_inr:asc">Sort: Amount ↑</option>
              <option value="due_date:asc">Sort: Due date ↑</option>
              <option value="updated_at:desc">Sort: Recently updated</option>
            </select>
          </div>

          <div className="table-card">
            <table>
              <thead>
                <tr>
                  <th>Invoice</th>
                  <th>Customer</th>
                  <th>Amount</th>
                  <th>Due Date</th>
                  <th>Status</th>
                  <th>Step</th>
                  <th>Summary / Why</th>
                </tr>
              </thead>
              <tbody>
                {!data || data.items.length === 0 ? (
                  <tr>
                    <td colSpan={7} className="empty-state">
                      {tab === "needs_attention"
                        ? "Nothing needs your attention right now."
                        : "No invoices match these filters."}
                    </td>
                  </tr>
                ) : (
                  data.items.map((inv) => (
                    <tr
                      key={inv.id}
                      className={selectedInvoiceId === inv.id ? "selected" : ""}
                      onClick={() => openInvoice(inv.id)}
                    >
                      <td className="mono" style={{ fontWeight: 600 }}>
                        {inv.invoice_no}
                      </td>
                      <td>
                        <div>{inv.customer_name}</div>
                        <div style={{ fontSize: 12, color: "#6b7280" }}>{inv.contact_name}</div>
                      </td>
                      <td className="mono">Rs {inv.amount_inr.toLocaleString("en-IN")}</td>
                      <td className="mono">{inv.due_date}</td>
                      <td>
                        <span className={`badge badge-${inv.status}`}>
                          {inv.status === "needs_attention" && inv.attention_reason
                            ? ATTENTION_LABEL[inv.attention_reason]
                            : inv.status.replace("_", " ")}
                        </span>
                        {inv.paid_claim_count >= 2 && (
                          <div style={{ marginTop: 4 }}>
                            <span className="tag tag-warn">Repeat ×{inv.paid_claim_count}</span>
                          </div>
                        )}
                      </td>
                      <td className="mono">
                        {inv.current_step}/3
                      </td>
                      <td style={{ maxWidth: 320, fontSize: 12.5, color: "#374151" }}>
                        {inv.dispute_reason ||
                          inv.last_reply_summary ||
                          (inv.promised_date ? `Promised by ${inv.promised_date}` : "—")}
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>

            {data && data.total > 0 && (
              <div className="pagination">
                <span>
                  Showing {(data.page - 1) * data.page_size + 1}–
                  {Math.min(data.page * data.page_size, data.total)} of {data.total}
                </span>
                <div style={{ display: "flex", gap: 6 }}>
                  <button
                    className="btn btn-sm"
                    disabled={data.page <= 1}
                    onClick={() => setPage((p) => Math.max(1, p - 1))}
                  >
                    Prev
                  </button>
                  <span style={{ padding: "4px 6px" }}>
                    Page {data.page} / {data.total_pages}
                  </span>
                  <button
                    className="btn btn-sm"
                    disabled={data.page >= data.total_pages}
                    onClick={() => setPage((p) => p + 1)}
                  >
                    Next
                  </button>
                </div>
              </div>
            )}
          </div>
        </>
      ) : (
        <>
          <div className="filters-row">
            <select
              className="select"
              value={activityActor}
              onChange={(e) => setActivityActor(e.target.value)}
            >
              <option value="">All actors</option>
              <option value="agent">Agent</option>
              <option value="human">Human</option>
              <option value="system">System</option>
            </select>
          </div>

          <div className="table-card" style={{ padding: "8px 16px" }}>
            {activity.length === 0 ? (
              <div className="empty-state">No activity yet.</div>
            ) : (
              activity.map((a) => (
                <div
                  key={a.id}
                  className="activity-item"
                  style={{ cursor: a.invoice_id ? "pointer" : "default" }}
                  onClick={() => a.invoice_id && openInvoice(a.invoice_id)}
                >
                  <div className="activity-meta">
                    <span className="mono">{a.actor}</span>
                    <span>·</span>
                    <strong>{a.event_type}</strong>
                    {a.invoice_no && (
                      <>
                        <span>·</span>
                        <span className="mono">{a.invoice_no}</span>
                        <span>({a.customer_name})</span>
                      </>
                    )}
                    <span style={{ marginLeft: "auto" }}>
                      {new Date(a.created_at).toLocaleString()}
                    </span>
                  </div>
                  <div>{a.reason}</div>
                </div>
              ))
            )}
          </div>
        </>
      )}

      <InvoiceSidebar
        detail={detail}
        loading={detailLoading}
        onClose={closeInvoice}
        onActionComplete={(msg) => refreshAll(msg)}
      />

      <SimulateReplyModal
        open={simOpen}
        onClose={() => setSimOpen(false)}
        onSubmitted={(msg) => refreshAll(msg)}
      />

      {toast && <div className="toast">{toast}</div>}
    </div>
  );
}
