import React, { useCallback, useEffect, useState } from "react";
import { ApiError, apiClient } from "../api/client";
import type {
  Campaign,
  DirectoryDuplicateMatch,
  DirectoryEntry,
  Person,
} from "../types/api";

interface DirectoryViewProps {
  campaigns: Campaign[];
  onPromoted: (person: Person) => void;
  onOpenPerson?: (personId: string) => void;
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
  onOpenPerson,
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

  // Promote modal state
  const [activePromoteEntry, setActivePromoteEntry] = useState<DirectoryEntry | null>(null);
  const [dupLoading, setDupLoading] = useState(false);
  const [dupMatches, setDupMatches] = useState<DirectoryDuplicateMatch[]>([]);
  const [pSalutation, setPSalutation] = useState("");
  const [pCircle, setPCircle] = useState("Network");
  const [pEmail, setPEmail] = useState("");
  const [pLinkedin, setPLinkedin] = useState("");
  const [pAffiliation, setPAffiliation] = useState("");
  const [pPosition, setPPosition] = useState("");
  const [pGeography, setPGeography] = useState("");
  const [pKeepInTouch, setPKeepInTouch] = useState("");
  const [pCampaignId, setPCampaignId] = useState("");
  const [pHistory, setPHistory] = useState("");
  const [pPrivateNotes, setPPrivateNotes] = useState("");
  const [pFollowupPlan, setPFollowupPlan] = useState("");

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

  const openPromoteModal = async (entry: DirectoryEntry) => {
    setActivePromoteEntry(entry);
    const firstWord = entry.name.trim().split(/\s+/)[0] || "";
    setPSalutation(firstWord);
    setPCircle(promoteCircle.trim());
    setPEmail(entry.export_email || "");
    setPLinkedin(entry.linkedin_url || "");
    setPAffiliation(entry.organization || "");
    setPPosition(entry.role_at_export || "");
    setPGeography("");
    setPKeepInTouch("");
    setPCampaignId(promoteCampaignId);
    setPHistory("");
    setPPrivateNotes("");
    setPFollowupPlan("");
    setDupMatches([]);
    setDupLoading(true);
    try {
      const matches = await apiClient.listDirectoryDuplicates(entry.id);
      setDupMatches(matches);
    } catch {
      setDupMatches([]);
    } finally {
      setDupLoading(false);
    }
  };

  const closePromoteModal = () => {
    if (promotingId) {
      return;
    }
    setActivePromoteEntry(null);
    setDupMatches([]);
  };

  const submitPromote = async (linkToPersonId?: string) => {
    if (!activePromoteEntry) {
      return;
    }
    const entry = activePromoteEntry;
    const trimmedKit = pKeepInTouch.trim();
    const kitNum = trimmedKit ? Number(trimmedKit) : null;
    if (kitNum !== null && (!Number.isInteger(kitNum) || kitNum < 1)) {
      onNotify("err", "Keep in touch (days) must be a positive whole number.");
      return;
    }

    setPromotingId(entry.id);
    try {
      const res = await apiClient.promoteDirectoryEntry(entry.id, {
        circle: pCircle.trim(),
        salutation_name: pSalutation.trim(),
        export_email: pEmail.trim(),
        linkedin_url: pLinkedin.trim(),
        affiliation: pAffiliation.trim(),
        position: pPosition.trim(),
        geography: pGeography.trim(),
        keep_in_touch_days: kitNum,
        campaign_id: pCampaignId || null,
        history: pHistory.trim(),
        private_notes: pPrivateNotes.trim(),
        followup_plan: pFollowupPlan.trim(),
        link_to_person_id: linkToPersonId || null,
      });
      setEntries((prev) => prev.map((e) => (e.id === res.entry.id ? res.entry : e)));
      onPromoted(res.person);
      setActivePromoteEntry(null);
      setDupMatches([]);
      onNotify(
        "ok",
        res.linked_existing
          ? `Linked "${entry.name}" to existing contact "${res.person.name}" and merged your notes.`
          : res.already_promoted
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
          <label htmlFor="promoteCircleInput">Default circle on promote</label>
          <input
            id="promoteCircleInput"
            value={promoteCircle}
            onChange={(e) => setPromoteCircle(e.target.value)}
            placeholder="Network, Mentors..."
          />
        </div>
        <div className="field">
          <label htmlFor="promoteCampaignSelect">Default campaign on promote</label>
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
                <td>{[entry.role_at_export, entry.organization].filter(Boolean).join(" | ") || "-"}</td>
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
                    onOpenPerson ? (
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => onOpenPerson(entry.promoted_person_id!)}
                      >
                        Open Contact
                      </button>
                    ) : (
                      <span className="muted">In active contacts</span>
                    )
                  ) : (
                    <button
                      type="button"
                      className="btn btn-primary btn-sm promote-dir-btn"
                      data-promote-id={entry.id}
                      disabled={promotingId === entry.id}
                      onClick={() => void openPromoteModal(entry)}
                    >
                      Promote to Contact
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      {activePromoteEntry ? (
        <div
          className="dialog-backdrop"
          role="dialog"
          aria-modal="true"
          aria-labelledby="promoteDialogTitle"
        >
          <div
            className="dialog-card"
            style={{ maxWidth: "680px", maxHeight: "90vh", overflowY: "auto" }}
          >
            <div className="section-head" style={{ marginBottom: "0.75rem" }}>
              <div>
                <h3 id="promoteDialogTitle" className="section-title">
                  Promote "{activePromoteEntry.name}"
                </h3>
                <p className="muted">
                  Review possible duplicates in People and add notes before saving.
                </p>
              </div>
              <button type="button" className="btn btn-sm" onClick={closePromoteModal}>
                Cancel
              </button>
            </div>

            {dupLoading ? (
              <div className="card-section muted" style={{ marginBottom: "0.85rem" }}>
                Checking People for possible duplicates...
              </div>
            ) : dupMatches.length > 0 ? (
              <div
                id="promoteDuplicateWarnings"
                className="card-section"
                style={{
                  marginBottom: "0.9rem",
                  border: "1px solid #d97706",
                  background: "rgba(217, 119, 6, 0.08)",
                }}
              >
                <div style={{ fontWeight: 600, marginBottom: "0.45rem" }}>
                  Possible duplicate{dupMatches.length === 1 ? "" : "s"} already in People (
                  {dupMatches.length})
                </div>
                {dupMatches.map((m) => (
                  <div
                    key={m.person.id}
                    data-promote-dup-id={m.person.id}
                    style={{
                      display: "flex",
                      alignItems: "flex-start",
                      justifyContent: "space-between",
                      gap: "0.75rem",
                      borderTop: "1px solid var(--rule)",
                      paddingTop: "0.5rem",
                      marginTop: "0.5rem",
                    }}
                  >
                    <div>
                      <strong>{m.person.name}</strong>
                      <div className="muted" style={{ fontSize: "0.82rem" }}>
                        {[m.person.circle, m.person.position, m.person.affiliation, m.person.primary_email]
                          .filter(Boolean)
                          .join(" | ") || "No additional details"}
                      </div>
                      <div style={{ display: "flex", gap: "0.3rem", flexWrap: "wrap", marginTop: "0.25rem" }}>
                        {m.match_reasons.map((r, idx) => (
                          <span key={`${r.kind}-${idx}`} className="pill pill-info">
                            {r.label}
                          </span>
                        ))}
                      </div>
                    </div>
                    <div className="btn-row" style={{ flexShrink: 0 }}>
                      <button
                        type="button"
                        className="btn btn-primary btn-sm"
                        data-link-existing-id={m.person.id}
                        disabled={Boolean(promotingId)}
                        onClick={() => void submitPromote(m.person.id)}
                      >
                        Link to Existing
                      </button>
                      {onOpenPerson ? (
                        <button
                          type="button"
                          className="btn btn-sm"
                          onClick={() => {
                            closePromoteModal();
                            onOpenPerson(m.person.id);
                          }}
                        >
                          View
                        </button>
                      ) : null}
                    </div>
                  </div>
                ))}
              </div>
            ) : null}

            <div className="form-grid" style={{ marginBottom: "0.75rem" }}>
              <div className="field">
                <label htmlFor="promoSalutation">Dear... (salutation)</label>
                <input
                  id="promoSalutation"
                  value={pSalutation}
                  onChange={(e) => setPSalutation(e.target.value)}
                />
              </div>
              <div className="field">
                <label htmlFor="promoCircle">Circle</label>
                <input
                  id="promoCircle"
                  value={pCircle}
                  onChange={(e) => setPCircle(e.target.value)}
                  placeholder="Friends, Network, Mentors..."
                />
              </div>
              <div className="field">
                <label htmlFor="promoEmail">Email</label>
                <input
                  id="promoEmail"
                  value={pEmail}
                  onChange={(e) => setPEmail(e.target.value)}
                />
              </div>
              <div className="field">
                <label htmlFor="promoLinkedin">LinkedIn URL</label>
                <input
                  id="promoLinkedin"
                  value={pLinkedin}
                  onChange={(e) => setPLinkedin(e.target.value)}
                />
              </div>
              <div className="field">
                <label htmlFor="promoAffiliation">Affiliation</label>
                <input
                  id="promoAffiliation"
                  value={pAffiliation}
                  onChange={(e) => setPAffiliation(e.target.value)}
                />
              </div>
              <div className="field">
                <label htmlFor="promoPosition">Position</label>
                <input
                  id="promoPosition"
                  value={pPosition}
                  onChange={(e) => setPPosition(e.target.value)}
                />
              </div>
              <div className="field">
                <label htmlFor="promoGeography">Geography</label>
                <input
                  id="promoGeography"
                  value={pGeography}
                  onChange={(e) => setPGeography(e.target.value)}
                  placeholder="Boston, MA"
                />
              </div>
              <div className="field">
                <label htmlFor="promoKeepInTouch">Keep in touch (days)</label>
                <input
                  id="promoKeepInTouch"
                  type="number"
                  min={1}
                  value={pKeepInTouch}
                  onChange={(e) => setPKeepInTouch(e.target.value)}
                  placeholder="90"
                />
              </div>
              <div className="field" style={{ gridColumn: "1 / -1" }}>
                <label htmlFor="promoCampaign">Add to campaign (optional)</label>
                <select
                  id="promoCampaign"
                  value={pCampaignId}
                  onChange={(e) => setPCampaignId(e.target.value)}
                >
                  <option value="">None</option>
                  {campaigns.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.name}
                    </option>
                  ))}
                </select>
              </div>
              <div className="field" style={{ gridColumn: "1 / -1" }}>
                <label htmlFor="promoHistory">Relationship history</label>
                <textarea
                  id="promoHistory"
                  rows={2}
                  value={pHistory}
                  onChange={(e) => setPHistory(e.target.value)}
                  placeholder="How you know them..."
                />
              </div>
              <div className="field" style={{ gridColumn: "1 / -1" }}>
                <label htmlFor="promoPrivateNotes">Private notes</label>
                <textarea
                  id="promoPrivateNotes"
                  rows={2}
                  value={pPrivateNotes}
                  onChange={(e) => setPPrivateNotes(e.target.value)}
                  placeholder="Private context not shown in emails..."
                />
              </div>
              <div className="field" style={{ gridColumn: "1 / -1" }}>
                <label htmlFor="promoFollowupPlan">Follow-up plan</label>
                <textarea
                  id="promoFollowupPlan"
                  rows={2}
                  value={pFollowupPlan}
                  onChange={(e) => setPFollowupPlan(e.target.value)}
                  placeholder="Next steps or topics to mention..."
                />
              </div>
            </div>

            <div className="btn-row" style={{ justifyContent: "flex-end" }}>
              <button
                type="button"
                className="btn btn-sm"
                onClick={closePromoteModal}
                disabled={Boolean(promotingId)}
              >
                Cancel
              </button>
              <button
                type="button"
                id="confirmPromoteNewBtn"
                className="btn btn-primary btn-sm"
                disabled={Boolean(promotingId)}
                onClick={() => void submitPromote()}
              >
                {promotingId
                  ? "Saving..."
                  : dupMatches.length > 0
                    ? "Promote Anyway (Create New)"
                    : "Promote to Contact"}
              </button>
            </div>
          </div>
        </div>
      ) : null}
    </section>
  );
};
