import React, { useCallback, useEffect, useState } from "react";
import { ApiError, apiClient } from "../api/client";
import type { Campaign, DirectoryEntry, Person } from "../types/api";

interface DirectoryViewProps {
  campaigns: Campaign[];
  onPromoted: (person: Person) => void;
  onNotify: (kind: "ok" | "err" | "warn" | "info", text: string) => void;
}

function safeHttpUrl(raw: string | null | undefined): string | null {
  const trimmed = (raw || "").trim();
  if (!trimmed) {
    return null;
  }
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "https:" || parsed.protocol === "http:" ? parsed.href : null;
  } catch {
    return null;
  }
}

function safeMailtoHref(raw: string | null | undefined): string | null {
  const trimmed = (raw || "").trim();
  if (!trimmed) {
    return null;
  }
  const address = trimmed.replace(/^mailto:/i, "").trim();
  if (!/^[^\s@<>?#/\\]+@[^\s@<>?#/\\]+\.[^\s@<>?#/\\]+$/.test(address)) {
    return null;
  }
  return `mailto:${address}`;
}

export const DirectoryView: React.FC<DirectoryViewProps> = ({
  campaigns,
  onPromoted,
  onNotify,
}) => {
  const [entries, setEntries] = useState<DirectoryEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [unpromotedOnly, setUnpromotedOnly] = useState(false);
  const [promoteCircle, setPromoteCircle] = useState("Network");
  const [promoteCampaignId, setPromoteCampaignId] = useState("");
  const [promotingId, setPromotingId] = useState<string | null>(null);
  const [showAddForm, setShowAddForm] = useState(false);
  const [newName, setNewName] = useState("");
  const [newOrg, setNewOrg] = useState("");
  const [newRole, setNewRole] = useState("");
  const [newEmail, setNewEmail] = useState("");
  const [newLinkedin, setNewLinkedin] = useState("");

  const loadDirectory = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const list = await apiClient.listDirectory({
        q: query.trim() || undefined,
        unpromoted_only: unpromotedOnly,
        limit: 500,
      });
      setEntries(list);
    } catch (err) {
      setError(
        err instanceof ApiError ? err.friendlyMessage : "Failed to load directory entries.",
      );
    } finally {
      setLoading(false);
    }
  }, [query, unpromotedOnly]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      void loadDirectory();
    }, 120);
    return () => window.clearTimeout(timer);
  }, [loadDirectory]);

  const handlePromote = async (entry: DirectoryEntry) => {
    setPromotingId(entry.id);
    try {
      const res = await apiClient.promoteDirectoryEntry(entry.id, {
        circle: promoteCircle.trim(),
        campaign_id: promoteCampaignId || null,
      });
      setEntries((prev) => prev.map((e) => (e.id === res.entry.id ? res.entry : e)));
      onPromoted(res.person);
      onNotify(
        "ok",
        res.already_promoted
          ? `"${entry.name}" was already promoted to active contacts.`
          : `Promoted "${entry.name}" into active contacts.`,
      );
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to promote directory entry.",
      );
    } finally {
      setPromotingId(null);
    }
  };

  const handleCreateEntry = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newName.trim()) {
      return;
    }
    try {
      const created = await apiClient.createDirectoryEntry({
        name: newName.trim(),
        organization: newOrg.trim(),
        role_at_export: newRole.trim(),
        export_email: newEmail.trim(),
        linkedin_url: newLinkedin.trim(),
      });
      setEntries((prev) => [created, ...prev]);
      setNewName("");
      setNewOrg("");
      setNewRole("");
      setNewEmail("");
      setNewLinkedin("");
      setShowAddForm(false);
      onNotify("ok", `Added "${created.name}" to directory.`);
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to add directory entry.",
      );
    }
  };

  return (
    <section className="card" aria-label="Imported directory search and promotion">
      <div className="section-head">
        <div>
          <h2 className="section-title">Imported Directory</h2>
          <p className="muted">
            Search archived directory imports and promote selected people into your active contact
            list without cluttering active outreach.
          </p>
        </div>
        <button
          type="button"
          className="btn btn-sm"
          onClick={() => setShowAddForm((v) => !v)}
        >
          {showAddForm ? "Cancel" : "+ Add Directory Entry"}
        </button>
      </div>

      {showAddForm ? (
        <form onSubmit={handleCreateEntry} className="card-section form-grid" style={{ marginBottom: "0.9rem" }}>
          <div className="field">
            <label htmlFor="dirNewName">Name</label>
            <input id="dirNewName" value={newName} onChange={(e) => setNewName(e.target.value)} required />
          </div>
          <div className="field">
            <label htmlFor="dirNewOrg">Organization</label>
            <input id="dirNewOrg" value={newOrg} onChange={(e) => setNewOrg(e.target.value)} />
          </div>
          <div className="field">
            <label htmlFor="dirNewRole">Role</label>
            <input id="dirNewRole" value={newRole} onChange={(e) => setNewRole(e.target.value)} />
          </div>
          <div className="field">
            <label htmlFor="dirNewEmail">Email</label>
            <input id="dirNewEmail" value={newEmail} onChange={(e) => setNewEmail(e.target.value)} />
          </div>
          <div className="field">
            <label htmlFor="dirNewLinkedin">LinkedIn URL</label>
            <input id="dirNewLinkedin" value={newLinkedin} onChange={(e) => setNewLinkedin(e.target.value)} />
          </div>
          <div className="field" style={{ justifyContent: "flex-end" }}>
            <button type="submit" className="btn btn-primary btn-sm">
              Save Directory Entry
            </button>
          </div>
        </form>
      ) : null}

      <div className="form-grid" style={{ marginBottom: "0.9rem" }}>
        <div className="field">
          <label htmlFor="directorySearchInput">Search directory</label>
          <input
            id="directorySearchInput"
            type="search"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Name, organization, role, or email..."
          />
        </div>
        <div className="field">
          <label htmlFor="promoteCircleInput">Circle on promote</label>
          <input
            id="promoteCircleInput"
            value={promoteCircle}
            onChange={(e) => setPromoteCircle(e.target.value)}
            placeholder="Network, Mentors..."
          />
        </div>
        <div className="field">
          <label htmlFor="promoteCampaignSelect">Add to campaign on promote (optional)</label>
          <select
            id="promoteCampaignSelect"
            value={promoteCampaignId}
            onChange={(e) => setPromoteCampaignId(e.target.value)}
          >
            <option value="">None</option>
            {campaigns.map((c) => (
              <option key={c.id} value={c.id}>
                {c.name}
              </option>
            ))}
          </select>
        </div>
        <div className="field" style={{ justifyContent: "flex-end" }}>
          <label className="field-inline">
            <input
              id="unpromotedOnlyCheckbox"
              type="checkbox"
              checked={unpromotedOnly}
              onChange={(e) => setUnpromotedOnly(e.target.checked)}
            />
            Show unpromoted only
          </label>
        </div>
      </div>

      {loading ? (
        <div className="loading-state" role="status">
          Searching directory...
        </div>
      ) : error ? (
        <div className="error-state" role="alert">
          <p>{error}</p>
          <button
            type="button"
            className="btn btn-sm"
            style={{ marginTop: "0.5rem" }}
            onClick={() => void loadDirectory()}
          >
            Retry
          </button>
        </div>
      ) : entries.length === 0 ? (
        <div className="empty-state">
          No directory entries found. Import an .xlsx workbook or add an entry above.
        </div>
      ) : (
        <table className="data-table" id="directoryTable">
          <thead>
            <tr>
              <th>Name</th>
              <th>Organization &amp; Role</th>
              <th>Email / LinkedIn</th>
              <th>Status</th>
              <th>Action</th>
            </tr>
          </thead>
          <tbody>
            {entries.map((entry) => (
              <tr key={entry.id} data-directory-id={entry.id}>
                <td>
                  <strong>{entry.name}</strong>
                </td>
                <td>{[entry.role_at_export, entry.organization].filter(Boolean).join(" · ") || "-"}</td>
                <td>
                  {(() => {
                    const emailText = (entry.export_email || "").trim();
                    const mailtoHref = safeMailtoHref(emailText);
                    const linkedinText = (entry.linkedin_url || "").trim();
                    const linkedinHref = safeHttpUrl(linkedinText);
                    return (
                      <>
                        <div>
                          {mailtoHref ? (
                            <a href={mailtoHref}>{emailText}</a>
                          ) : (
                            emailText || "-"
                          )}
                        </div>
                        {linkedinText ? (
                          <div className="muted">
                            {linkedinHref ? (
                              <a
                                href={linkedinHref}
                                target="_blank"
                                rel="noopener noreferrer"
                              >
                                {linkedinText}
                              </a>
                            ) : (
                              linkedinText
                            )}
                          </div>
                        ) : null}
                      </>
                    );
                  })()}
                </td>
                <td>
                  {entry.promoted_person_id ? (
                    <span className="pill pill-ok">Promoted</span>
                  ) : (
                    <span className="pill pill-neutral">Directory only</span>
                  )}
                </td>
                <td>
                  {entry.promoted_person_id ? (
                    <span className="muted">In active contacts</span>
                  ) : (
                    <button
                      type="button"
                      className="btn btn-primary btn-sm promote-dir-btn"
                      data-promote-id={entry.id}
                      disabled={promotingId === entry.id}
                      onClick={() => void handlePromote(entry)}
                    >
                      {promotingId === entry.id ? "Promoting..." : "Promote to Contact"}
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
};
