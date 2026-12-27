import React, { useEffect, useState } from "react";
import { api, InvoiceDetail, ReplyIntent } from "../api";

interface Props {
  detail: InvoiceDetail | null;
  loading: boolean;
  onClose: () => void;
  onActionComplete: (msg: string) => void;
}

const REASON_LABELS: Record<string, string> = {
  says_paid: "Customer says paid",
  dispute: "Dispute raised",
  promise_date_passed: "Promise date passed",
  no_reply: "No reply (playbook ended)",
  needs_review: "Needs review (low confidence / overlap)",
  delivery_failed: "Email delivery failed (needs human check)",
};

export const InvoiceSidebar: React.FC<Props> = ({
  detail,
  loading,
  onClose,
  onActionComplete,
}) => {
  const [note, setNote] = useState("");
  const [partialAmt, setPartialAmt] = useState("");
  const [overrideIntent, setOverrideIntent] = useState<ReplyIntent>("promise_to_pay");
  const [promisedDate, setPromisedDate] = useState("");
  const [promisedAmount, setPromisedAmount] = useState("");
  const [busy, setBusy] = useState(false);

  const invoiceId = detail?.invoice?.id;
  useEffect(() => {
    setNote("");
    setPartialAmt("");
    setPromisedDate("");
    setPromisedAmount("");
    setOverrideIntent("promise_to_pay");
  }, [invoiceId]);

  if (!detail && !loading) return null;

  const inv = detail?.invoice;

  const run = async (
    action:
      | "confirm_paid"
      | "confirm_partial_paid"
      | "not_received"
      | "resolve_dispute"
      | "resume_chasing"
      | "close"
      | "approve_review"
      | "override_review"
  ) => {
    if (!inv) return;
    setBusy(true);
    try {
      const confirmedVal =
        action === "confirm_partial_paid"
          ? Number(partialAmt || inv.claimed_paid_amount || 0)
          : undefined;
      await api.runHumanAction(inv.id, {
        action,
        note: note.trim() || undefined,
        confirmed_amount: confirmedVal && confirmedVal > 0 ? confirmedVal : undefined,
        override_intent: action === "override_review" ? overrideIntent : undefined,
        promised_date: action === "override_review" && promisedDate ? promisedDate : undefined,
        promised_amount:
          action === "override_review" && promisedAmount ? Number(promisedAmount) : undefined,
      });
      setNote("");
      setPartialAmt("");
      onActionComplete(`Updated ${inv.invoice_no} (${action.replace(/_/g, " ")})`);
    } catch (e) {
      alert(e instanceof Error ? e.message : "Action failed");
    } finally {
      setBusy(false);
    }
  };

  const chaseSingle = async () => {
    if (!inv) return;
    setBusy(true);
    try {
      await api.startChasing([inv.id]);
      onActionComplete(`Started chasing ${inv.invoice_no}`);
    } catch (e) {
      alert(e instanceof Error ? e.message : "Failed to start chasing");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="drawer-backdrop" onClick={onClose}>
      <aside className="drawer" onClick={(e) => e.stopPropagation()}>
        <div className="drawer-header">
          <div>
            <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <strong className="mono" style={{ fontSize: 16 }}>
                {inv ? inv.invoice_no : "Loading..."}
              </strong>
              {inv && <span className={`badge badge-${inv.status}`}>{inv.status.replace("_", " ")}</span>}
            </div>
            {inv && (
              <div style={{ fontSize: 12.5, color: "#6b7280", marginTop: 2 }}>
                {inv.customer_name} · {inv.contact_name} ({inv.effective_email})
              </div>
            )}
          </div>
          <button className="btn btn-sm" onClick={onClose}>
            Close
          </button>
        </div>

        <div className="drawer-body">
          {loading || !inv ? (
            <div className="empty-state">Loading invoice details...</div>
          ) : (
            <>
              {/* Quick start for a single pending invoice (great for live SMTP testing) */}
              {inv.status === "pending" && (
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", padding: "10px 12px", background: "#f9fafb", border: "1px solid #e5e7eb", borderRadius: 6 }}>
                  <span style={{ fontSize: 12.5, color: "#4b5563" }}>
                    Ready to send Day 0 reminder to <strong>{inv.effective_email}</strong>
                  </span>
                  <button className="btn btn-primary btn-sm" disabled={busy} onClick={chaseSingle}>
                    Start chasing this invoice
                  </button>
                </div>
              )}

              {/* Human Action Box if Needs Attention */}
              {inv.status === "needs_attention" && (
                <div className="action-box">
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                    <strong style={{ fontSize: 13 }}>
                      {REASON_LABELS[inv.attention_reason || ""] || "Needs attention"}
                    </strong>
                    {inv.paid_claim_count >= 2 && (
                      <span className="tag tag-warn">Repeat claim ×{inv.paid_claim_count}</span>
                    )}
                  </div>

                  {inv.last_reply_summary && (
                    <div style={{ fontSize: 13 }}>
                      <span style={{ color: "#6b7280" }}>Customer said: </span>
                      "{inv.last_reply_summary}"
                    </div>
                  )}

                  {inv.dispute_reason && (
                    <div style={{ fontSize: 13 }}>
                      <span style={{ color: "#6b7280" }}>Dispute reason: </span>
                      {inv.dispute_reason}
                    </div>
                  )}

                  {inv.claimed_paid_utr && (
                    <div style={{ fontSize: 13 }}>
                      <span style={{ color: "#6b7280" }}>UTR / Ref: </span>
                      <span className="mono">{inv.claimed_paid_utr}</span>
                    </div>
                  )}

                  {inv.attention_reason === "needs_review" && inv.pending_review?.suggested_action && (
                    <div
                      style={{
                        background: "#fff",
                        border: "1px solid #e5e7eb",
                        borderRadius: 6,
                        padding: 10,
                        fontSize: 12.5,
                      }}
                    >
                      <div>
                        <strong>Agent suggestion:</strong>{" "}
                        <span className="mono">{inv.pending_review.suggested_action.intent}</span> (
                        {Math.round(inv.pending_review.suggested_action.confidence * 100)}% confidence)
                      </div>
                      <div style={{ color: "#4b5563", marginTop: 4 }}>
                        {inv.pending_review.suggested_action.reason}
                      </div>
                      {inv.pending_review.similar_precedents &&
                        inv.pending_review.similar_precedents.length > 0 && (
                          <div style={{ marginTop: 8, paddingTop: 6, borderTop: "1px solid #f3f4f6" }}>
                            <div style={{ fontWeight: 600, fontSize: 11.5, color: "#6b7280" }}>
                              Similar past human decisions:
                            </div>
                            {inv.pending_review.similar_precedents.map((p) => (
                              <div key={p.id} style={{ marginTop: 4, fontSize: 12 }}>
                                • <strong>{p.chosen_intent}</strong> ({Math.round(p.similarity * 100)}% match) —{" "}
                                {p.human_reason}
                              </div>
                            ))}
                          </div>
                        )}
                    </div>
                  )}

                  <input
                    className="input"
                    placeholder="Optional note (recorded in Activity log)..."
                    value={note}
                    onChange={(e) => setNote(e.target.value)}
                  />

                  {inv.attention_reason === "says_paid" && (
                    <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                      <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                        <button className="btn btn-primary btn-sm" disabled={busy} onClick={() => run("confirm_paid")}>
                          Confirm full payment
                        </button>
                        <button className="btn btn-sm" disabled={busy} onClick={() => run("not_received")}>
                          Not received (resume chasing)
                        </button>
                        <button className="btn btn-danger btn-sm" disabled={busy} onClick={() => run("close")}>
                          Close invoice
                        </button>
                      </div>
                      <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center", paddingTop: 6, borderTop: "1px solid #fee2e2" }}>
                        <input
                          className="input"
                          style={{ width: 150 }}
                          type="number"
                          placeholder={`Partial (e.g. ${inv.claimed_paid_amount || Math.round(inv.remaining_amount / 2)})`}
                          value={partialAmt}
                          onChange={(e) => setPartialAmt(e.target.value)}
                        />
                        <button
                          className="btn btn-sm"
                          disabled={busy}
                          onClick={() => run("confirm_partial_paid")}
                        >
                          Confirm partial & track balance
                        </button>
                      </div>
                    </div>
                  )}

                  {inv.attention_reason === "dispute" && (
                    <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                      <button className="btn btn-primary btn-sm" disabled={busy} onClick={() => run("resolve_dispute")}>
                        Mark resolved (resume chasing)
                      </button>
                      <button className="btn btn-danger btn-sm" disabled={busy} onClick={() => run("close")}>
                        Close invoice
                      </button>
                    </div>
                  )}

                  {(inv.attention_reason === "promise_date_passed" ||
                    inv.attention_reason === "no_reply" ||
                    inv.attention_reason === "delivery_failed") && (
                    <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                      <button className="btn btn-primary btn-sm" disabled={busy} onClick={() => run("resume_chasing")}>
                        Resume chasing
                      </button>
                      <button className="btn btn-danger btn-sm" disabled={busy} onClick={() => run("close")}>
                        Close with note
                      </button>
                    </div>
                  )}

                  {inv.attention_reason === "needs_review" && (
                    <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                      <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                        <button className="btn btn-primary btn-sm" disabled={busy} onClick={() => run("approve_review")}>
                          Approve suggestion
                        </button>
                        <button className="btn btn-danger btn-sm" disabled={busy} onClick={() => run("close")}>
                          Close invoice
                        </button>
                      </div>
                      <div
                        style={{
                          display: "flex",
                          gap: 6,
                          flexWrap: "wrap",
                          alignItems: "center",
                          paddingTop: 6,
                          borderTop: "1px solid #fee2e2",
                        }}
                      >
                        <select
                          className="select"
                          value={overrideIntent}
                          onChange={(e) => setOverrideIntent(e.target.value as ReplyIntent)}
                        >
                          <option value="promise_to_pay">Override: Promise to pay</option>
                          <option value="says_paid">Override: Says paid</option>
                          <option value="dispute">Override: Dispute</option>
                          <option value="other">Override: Other (continue playbook)</option>
                        </select>
                        {overrideIntent === "promise_to_pay" && (
                          <>
                            <input
                              className="input"
                              style={{ width: 130 }}
                              type="date"
                              value={promisedDate}
                              onChange={(e) => setPromisedDate(e.target.value)}
                            />
                            <input
                              className="input"
                              style={{ width: 100 }}
                              type="number"
                              placeholder="Amount"
                              value={promisedAmount}
                              onChange={(e) => setPromisedAmount(e.target.value)}
                            />
                          </>
                        )}
                        <button className="btn btn-sm" disabled={busy} onClick={() => run("override_review")}>
                          Apply override
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              )}

              {/* Invoice Fields */}
              <div>
                <h3 className="section-title">Invoice Details</h3>
                <div className="detail-grid">
                  <div className="detail-field">
                    <span className="detail-label">Amount (Remaining)</span>
                    <span className="detail-value mono">
                      Rs {inv.amount_inr.toLocaleString("en-IN")}
                      {inv.paid_amount > 0 && ` (Rem: Rs ${inv.remaining_amount.toLocaleString("en-IN")})`}
                    </span>
                  </div>
                  <div className="detail-field">
                    <span className="detail-label">Due Date</span>
                    <span className="detail-value mono">{inv.due_date}</span>
                  </div>
                  <div className="detail-field">
                    <span className="detail-label">Invoice Date</span>
                    <span className="detail-value mono">{inv.invoice_date}</span>
                  </div>
                  <div className="detail-field">
                    <span className="detail-label">Playbook Progress</span>
                    <span className="detail-value">
                      Cycle {inv.chase_cycle} · Step {inv.current_step} / 3
                    </span>
                  </div>
                  <div className="detail-field">
                    <span className="detail-label">Next Scheduled Action</span>
                    <span className="detail-value mono">
                      {inv.next_action_at ? new Date(inv.next_action_at).toLocaleTimeString() : "—"}
                    </span>
                  </div>
                  <div className="detail-field">
                    <span className="detail-label">Promised Date / Amt</span>
                    <span className="detail-value">
                      {inv.promised_date
                        ? `${inv.promised_date}${inv.promised_amount ? ` (Rs ${inv.promised_amount.toLocaleString("en-IN")})` : ""}`
                        : "—"}
                    </span>
                  </div>
                  <div className="detail-field">
                    <span className="detail-label">Claimed Paid / UTR</span>
                    <span className="detail-value">
                      {inv.claimed_paid_amount
                        ? `Rs ${inv.claimed_paid_amount.toLocaleString("en-IN")}${inv.claimed_paid_utr ? ` · ${inv.claimed_paid_utr}` : ""}`
                        : "—"}
                    </span>
                  </div>
                  <div className="detail-field">
                    <span className="detail-label">Dispute / Closed Note</span>
                    <span className="detail-value">{inv.dispute_reason || inv.closed_note || "—"}</span>
                  </div>
                </div>
                {inv.tags.length > 0 && (
                  <div style={{ marginTop: 8 }}>
                    {inv.tags.map((t) => (
                      <span key={t} className={`tag ${t.includes("repeat") ? "tag-warn" : ""}`}>
                        {t}
                      </span>
                    ))}
                  </div>
                )}
              </div>

              {/* Email Thread */}
              <div>
                <h3 className="section-title">Email Thread ({detail.messages.length})</h3>
                {detail.messages.length === 0 ? (
                  <div style={{ color: "#6b7280", fontSize: 13 }}>No emails sent or received yet.</div>
                ) : (
                  detail.messages.map((m) => (
                    <div key={m.id} className={`msg-item ${m.direction}`}>
                      <div className="msg-meta">
                        <strong>{m.direction === "outbound" ? "Agent → Customer" : "Customer → Agent"}</strong>
                        <span>{new Date(m.created_at).toLocaleString()}</span>
                      </div>
                      <div style={{ fontSize: 12.5, fontWeight: 500 }}>{m.subject}</div>
                      <p className="msg-body">{m.body}</p>
                    </div>
                  ))
                )}
              </div>

              {/* Activity Timeline */}
              <div>
                <h3 className="section-title">Activity ({detail.activity.length})</h3>
                {detail.activity.map((a) => (
                  <div key={a.id} className="activity-item">
                    <div className="activity-meta">
                      <span className="mono">{a.actor}</span>
                      <span>·</span>
                      <span>{a.event_type}</span>
                      <span>·</span>
                      <span>{new Date(a.created_at).toLocaleTimeString()}</span>
                    </div>
                    <div>{a.reason}</div>
                  </div>
                ))}
              </div>
            </>
          )}
        </div>
      </aside>
    </div>
  );
};
