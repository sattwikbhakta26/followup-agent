import React, { useEffect, useState } from "react";
import { api, SampleReply } from "../api";

interface Props {
  open: boolean;
  onClose: () => void;
  onSubmitted: (msg: string) => void;
}

export const SimulateReplyModal: React.FC<Props> = ({ open, onClose, onSubmitted }) => {
  const [samples, setSamples] = useState<SampleReply[]>([]);
  const [selectedSampleId, setSelectedSampleId] = useState<string>("");
  const [customerName, setCustomerName] = useState("");
  const [invoiceNo, setInvoiceNo] = useState("");
  const [fromEmail, setFromEmail] = useState("customer.test@example.com");
  const [subject, setSubject] = useState("Re: Payment reminder");
  const [body, setBody] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (open && samples.length === 0) {
      api.getSampleReplies().then((r) => setSamples(r.items)).catch(() => {});
    }
  }, [open, samples.length]);

  if (!open) return null;

  const handleSampleChange = (val: string) => {
    setSelectedSampleId(val);
    const s = samples.find((x) => String(x.id) === val);
    if (s) {
      setCustomerName(s.customer);
      setInvoiceNo(s.invoices[0] || "");
      setSubject(
        s.invoices.length > 0
          ? `Re: Payment reminder: ${s.invoices.join(", ")}`
          : `Re: Payment reminder (${s.customer})`
      );
      setBody(s.body);
    }
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!body.trim()) return;
    setBusy(true);
    try {
      const res = await api.simulateReply({
        from_email: fromEmail.trim() || "customer@example.com",
        subject: subject.trim() || "Re: Payment reminder",
        body: body.trim(),
        customer_name: customerName.trim() || undefined,
        invoice_no: invoiceNo.trim() || undefined,
      });
      onSubmitted(`Processed reply (${String(res.status || "ok")})`);
      onClose();
    } catch (err) {
      alert(err instanceof Error ? err.message : "Failed to process reply");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <form className="modal" onClick={(e) => e.stopPropagation()} onSubmit={handleSubmit}>
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <strong style={{ fontSize: 15 }}>Simulate Inbound Customer Reply</strong>
          <button type="button" className="btn btn-sm" onClick={onClose}>
            Close
          </button>
        </div>

        <label style={{ fontSize: 12, color: "#6b7280" }}>
          Pick from sample_replies.md (optional)
          <select
            className="select"
            style={{ width: "100%", marginTop: 4 }}
            value={selectedSampleId}
            onChange={(e) => handleSampleChange(e.target.value)}
          >
            <option value="">— Custom reply —</option>
            {samples.map((s) => (
              <option key={s.id} value={s.id}>
                #{s.id} · {s.customer} ({s.invoices.join(", ")}) — {s.body.slice(0, 60)}
              </option>
            ))}
          </select>
        </label>

        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 8 }}>
          <input
            className="input"
            placeholder="Customer name (e.g. Sharma Traders)"
            value={customerName}
            onChange={(e) => setCustomerName(e.target.value)}
          />
          <input
            className="input"
            placeholder="Invoice # (optional, e.g. INV-101)"
            value={invoiceNo}
            onChange={(e) => setInvoiceNo(e.target.value)}
          />
        </div>

        <input
          className="input"
          placeholder="From email"
          value={fromEmail}
          onChange={(e) => setFromEmail(e.target.value)}
        />

        <input
          className="input"
          placeholder="Subject"
          value={subject}
          onChange={(e) => setSubject(e.target.value)}
        />

        <textarea
          className="input"
          rows={4}
          placeholder="Customer reply text..."
          value={body}
          onChange={(e) => setBody(e.target.value)}
          required
        />

        <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
          <button type="button" className="btn" onClick={onClose}>
            Cancel
          </button>
          <button type="submit" className="btn btn-primary" disabled={busy}>
            {busy ? "Processing..." : "Send to Inbound Pipeline"}
          </button>
        </div>
      </form>
    </div>
  );
};
