import React, { useEffect, useState } from "react";

interface ScheduleSendDialogProps {
  open: boolean;
  initialAction: "send" | "schedule";
  recipients: string[];
  subject: string;
  defaultBcc: string;
  fromEmail: string;
  smtpConfigured: boolean;
  busy: boolean;
  onClose: () => void;
  onSendNow: (opts: { mode: "live" | "test"; bcc: string }) => Promise<void>;
  onSchedule: (opts: { mode: "live" | "test"; sendAtIso: string; bcc: string }) => Promise<void>;
}

function defaultTomorrowLocalInput(): string {
  const d = new Date(Date.now() + 24 * 60 * 60 * 1000);
  d.setMinutes(0, 0, 0);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export const ScheduleSendDialog: React.FC<ScheduleSendDialogProps> = ({
  open,
  initialAction,
  recipients,
  subject,
  defaultBcc,
  fromEmail,
  smtpConfigured,
  busy,
  onClose,
  onSendNow,
  onSchedule,
}) => {
  const [action, setAction] = useState<"send" | "schedule">(initialAction);
  const [deliveryMode, setDeliveryMode] = useState<"live" | "test">("live");
  const [sendAtLocal, setSendAtLocal] = useState(defaultTomorrowLocalInput);
  const [bcc, setBcc] = useState(defaultBcc);

  useEffect(() => {
    if (open) {
      setAction(initialAction);
      setDeliveryMode("live");
      setBcc(defaultBcc);
      setSendAtLocal(defaultTomorrowLocalInput());
    }
  }, [open, initialAction, defaultBcc]);

  if (!open) {
    return null;
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (action === "send") {
      await onSendNow({ mode: deliveryMode, bcc });
      return;
    }
    const parsed = new Date(sendAtLocal);
    const iso = Number.isNaN(parsed.getTime())
      ? new Date(Date.now() + 3600_000).toISOString()
      : parsed.toISOString();
    await onSchedule({ mode: deliveryMode, sendAtIso: iso, bcc });
  };

  return (
    <div
      className="dialog-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="scheduleDialogTitle"
      id="scheduleSendDialog"
    >
      <div className="dialog-card">
        <div className="section-head">
          <h2 id="scheduleDialogTitle" className="section-title">
            {action === "schedule" ? "Schedule Card Delivery" : "Send Card"}
          </h2>
          <button type="button" className="btn btn-sm" onClick={onClose} disabled={busy}>
            Close
          </button>
        </div>

        {!smtpConfigured ? (
          <div className="stale-warning" role="note">
            No encrypted SMTP credential is configured in this workspace yet. Scheduling queues the
            message, while live sending requires configured SMTP credentials.
          </div>
        ) : null}

        <form onSubmit={handleSubmit}>
          <div className="btn-row" style={{ marginBottom: "0.85rem" }}>
            <button
              type="button"
              className={`btn btn-sm ${action === "schedule" ? "btn-primary" : ""}`}
              onClick={() => setAction("schedule")}
              disabled={busy}
            >
              Schedule for later
            </button>
            <button
              type="button"
              className={`btn btn-sm ${action === "send" ? "btn-primary" : ""}`}
              onClick={() => setAction("send")}
              disabled={busy}
            >
              Send now
            </button>
          </div>

          <div className="field" style={{ marginBottom: "0.7rem" }}>
            <label htmlFor="dialogDeliveryMode">Delivery mode</label>
            <select
              id="dialogDeliveryMode"
              value={deliveryMode}
              onChange={(e) => setDeliveryMode(e.target.value as "live" | "test")}
            >
              <option value="live">
                Live recipient ({recipients.length ? recipients.join(", ") : "none set"})
              </option>
              <option value="test">
                Test copy to self ({fromEmail || "workspace sender email"})
              </option>
            </select>
          </div>

          <div className="field" style={{ marginBottom: "0.7rem" }}>
            <label>Subject</label>
            <div className="muted" style={{ color: "var(--ink)" }}>
              {subject || "(untitled card)"}
            </div>
          </div>

          {action === "schedule" ? (
            <div className="field" style={{ marginBottom: "0.7rem" }}>
              <label htmlFor="dialogSendAtInput">Send time (local timezone)</label>
              <input
                id="dialogSendAtInput"
                type="datetime-local"
                value={sendAtLocal}
                onChange={(e) => setSendAtLocal(e.target.value)}
                required
              />
            </div>
          ) : null}

          <div className="field" style={{ marginBottom: "0.95rem" }}>
            <label htmlFor="dialogBccInput">Bcc addresses (comma-separated, optional)</label>
            <input
              id="dialogBccInput"
              type="text"
              value={bcc}
              onChange={(e) => setBcc(e.target.value)}
              placeholder="archive@example.com"
            />
          </div>

          <div className="btn-row" style={{ justifyContent: "flex-end" }}>
            <button type="button" className="btn" onClick={onClose} disabled={busy}>
              Cancel
            </button>
            <button
              type="submit"
              id="confirmDeliveryBtn"
              className="btn btn-primary"
              disabled={busy || (deliveryMode === "live" && recipients.length === 0)}
            >
              {busy
                ? "Working..."
                : action === "schedule"
                  ? "Confirm Schedule"
                  : deliveryMode === "test"
                    ? "Send Test Copy"
                    : "Send Card Now"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
};
