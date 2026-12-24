import React, { useCallback, useEffect, useMemo, useState } from "react";
import { ApiError, apiClient, resolveApiUrl } from "../api/client";
import type {
  FooterLinkItem,
  MediaAsset,
  Signer,
  SignerGroup,
} from "../types/api";
import { MediaUploadPanel } from "../components/MediaUploadPanel";

interface SignersMediaViewProps {
  signerGroups: SignerGroup[];
  mediaAssets: MediaAsset[];
  onDataChanged: () => Promise<void>;
  onNotify: (kind: "ok" | "err" | "warn" | "info", text: string) => void;
}

function parseLines(raw: string): string[] {
  return raw
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
}

function parseNonSigningNames(raw: string): string[] {
  return raw
    .split(/[\n,]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function validateFooterLinkClient(href: string): string | null {
  const trimmed = href.trim();
  if (!trimmed) {
    return "Link URL is required.";
  }
  if (/[\x00-\x1f\x7f]/.test(href)) {
    return "URL must not contain control characters, tabs, or line breaks.";
  }
  if (trimmed.startsWith("//")) {
    return "Protocol-relative URLs ('//...') are not allowed.";
  }
  const match = /^([a-zA-Z][a-zA-Z0-9+.-]*):/.exec(trimmed);
  if (!match) {
    return "URL must start with https:, http:, mailto:, or tel:.";
  }
  const scheme = match[1].toLowerCase();
  if (!["https", "http", "mailto", "tel"].includes(scheme)) {
    return `Disallowed URL scheme "${scheme}:". Only https:, http:, mailto:, and tel: are permitted.`;
  }
  return null;
}

export const SignersMediaView: React.FC<SignersMediaViewProps> = ({
  signerGroups,
  mediaAssets,
  onDataChanged,
  onNotify,
}) => {
  const [signers, setSigners] = useState<Signer[]>([]);
  const [loading, setLoading] = useState(true);
  const [mediaFilter, setMediaFilter] = useState<"all" | "photo" | "signature">("all");

  // Signer editor state
  const [editingSignerId, setEditingSignerId] = useState<string | null>(null);
  const [signerDisplayName, setSignerDisplayName] = useState("");
  const [signerSignatureName, setSignerSignatureName] = useState("");
  const [signerEmail, setSignerEmail] = useState("");
  const [signerTitle, setSignerTitle] = useState("");
  const [signerAssetId, setSignerAssetId] = useState("");
  const [signerFooterLines, setSignerFooterLines] = useState("");
  const [signerFooterLinks, setSignerFooterLinks] = useState<FooterLinkItem[]>([]);
  const [signerSaving, setSignerSaving] = useState(false);
  const [signerError, setSignerError] = useState<string | null>(null);

  // Signer group editor state
  const [editingGroupId, setEditingGroupId] = useState<string | null>(null);
  const [groupName, setGroupName] = useState("");
  const [groupClosing, setGroupClosing] = useState("Warmly,");
  const [groupNonSigning, setGroupNonSigning] = useState("");
  const [groupFooterStyle, setGroupFooterStyle] = useState("personal");
  const [groupFooterName, setGroupFooterName] = useState("");
  const [groupFooterLines, setGroupFooterLines] = useState("");
  const [groupFooterLinks, setGroupFooterLinks] = useState<FooterLinkItem[]>([]);
  const [groupStyleNotes, setGroupStyleNotes] = useState("");
  const [groupIsDefault, setGroupIsDefault] = useState(false);
  const [groupMemberIds, setGroupMemberIds] = useState<string[]>([]);
  const [memberToAddId, setMemberToAddId] = useState("");
  const [groupSaving, setGroupSaving] = useState(false);
  const [groupError, setGroupError] = useState<string | null>(null);

  // Media delete conflict feedback
  const [mediaActionError, setMediaActionError] = useState<string | null>(null);

  const loadSigners = useCallback(async () => {
    setLoading(true);
    try {
      const list = await apiClient.listSigners();
      setSigners(list);
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to load signers.",
      );
    } finally {
      setLoading(false);
    }
  }, [onNotify]);

  useEffect(() => {
    void loadSigners();
  }, [loadSigners]);

  const signatureAssets = useMemo(
    () => mediaAssets.filter((a) => a.asset_kind === "signature"),
    [mediaAssets],
  );

  const filteredMedia = useMemo(() => {
    if (mediaFilter === "all") {
      return mediaAssets;
    }
    return mediaAssets.filter((a) => a.asset_kind === mediaFilter);
  }, [mediaAssets, mediaFilter]);

  const signersById = useMemo(() => {
    const map = new Map<string, Signer>();
    for (const s of signers) {
      map.set(s.id, s);
    }
    return map;
  }, [signers]);

  const resetSignerForm = () => {
    setEditingSignerId(null);
    setSignerDisplayName("");
    setSignerSignatureName("");
    setSignerEmail("");
    setSignerTitle("");
    setSignerAssetId("");
    setSignerFooterLines("");
    setSignerFooterLinks([]);
    setSignerError(null);
  };

  const editSigner = (s: Signer) => {
    setEditingSignerId(s.id);
    setSignerDisplayName(s.display_name);
    setSignerSignatureName(s.signature_name);
    setSignerEmail(s.email);
    setSignerTitle(s.title);
    setSignerAssetId(s.signature_media_asset_id || "");
    setSignerFooterLines(s.footer_lines.join("\n"));
    setSignerFooterLinks(s.footer_links.map((lk) => ({ ...lk })));
    setSignerError(null);
  };

  const handleSaveSigner = async (e: React.FormEvent) => {
    e.preventDefault();
    setSignerError(null);
    if (!signerDisplayName.trim()) {
      setSignerError("Display name is required.");
      return;
    }
    const nonEmptyLinks = signerFooterLinks.filter((lk) => lk.label.trim() || lk.href.trim());
    for (const lk of nonEmptyLinks) {
      const urlErr = validateFooterLinkClient(lk.href);
      if (urlErr) {
        setSignerError(urlErr);
        return;
      }
    }

    setSignerSaving(true);
    try {
      const payload = {
        display_name: signerDisplayName.trim(),
        signature_name: signerSignatureName.trim(),
        email: signerEmail.trim(),
        title: signerTitle.trim(),
        signature_media_asset_id: signerAssetId || null,
        footer_lines: parseLines(signerFooterLines),
        footer_links: nonEmptyLinks.map((lk) => ({
          label: lk.label.trim() || lk.href.trim(),
          href: lk.href.trim(),
          underline: Boolean(lk.underline),
        })),
      };
      if (editingSignerId) {
        const updated = await apiClient.updateSigner(editingSignerId, payload);
        setSigners((prev) => prev.map((x) => (x.id === updated.id ? updated : x)));
        onNotify("ok", `Updated signer "${updated.display_name}".`);
      } else {
        const created = await apiClient.createSigner(payload);
        setSigners((prev) => [...prev, created]);
        onNotify("ok", `Created signer "${created.display_name}".`);
      }
      resetSignerForm();
      await onDataChanged();
    } catch (err) {
      const msg = err instanceof ApiError ? err.friendlyMessage : "Failed to save signer.";
      setSignerError(msg);
      onNotify("err", msg);
    } finally {
      setSignerSaving(false);
    }
  };

  const handleDeleteSigner = async (signerId: string) => {
    setSignerError(null);
    try {
      await apiClient.deleteSigner(signerId);
      setSigners((prev) => prev.filter((s) => s.id !== signerId));
      if (editingSignerId === signerId) {
        resetSignerForm();
      }
      await onDataChanged();
      onNotify("ok", "Deleted signer.");
    } catch (err) {
      const msg =
        err instanceof ApiError ? err.friendlyMessage : "Unable to delete signer.";
      setSignerError(msg);
      onNotify("err", msg);
    }
  };

  const resetGroupForm = () => {
    setEditingGroupId(null);
    setGroupName("");
    setGroupClosing("Warmly,");
    setGroupNonSigning("");
    setGroupFooterStyle("personal");
    setGroupFooterName("");
    setGroupFooterLines("");
    setGroupFooterLinks([]);
    setGroupStyleNotes("");
    setGroupIsDefault(false);
    setGroupMemberIds([]);
    setMemberToAddId("");
    setGroupError(null);
  };

  const editGroup = (g: SignerGroup) => {
    setEditingGroupId(g.id);
    setGroupName(g.name);
    setGroupClosing(g.closing_default || "Warmly,");
    setGroupNonSigning(g.non_signing_names.join(", "));
    setGroupFooterStyle(g.footer_style || "personal");
    setGroupFooterName(g.footer_name || "");
    setGroupFooterLines(g.footer_lines.join("\n"));
    setGroupFooterLinks(g.footer_links.map((lk) => ({ ...lk })));
    setGroupStyleNotes(g.style_notes_md || "");
    setGroupIsDefault(Boolean(g.is_default));
    setGroupMemberIds([...g.member_signer_ids]);
    setMemberToAddId("");
    setGroupError(null);
  };

  const handleAddMemberToGroup = () => {
    if (!memberToAddId) {
      return;
    }
    if (groupMemberIds.includes(memberToAddId)) {
      setGroupError("That signer is already in this group.");
      return;
    }
    setGroupError(null);
    setGroupMemberIds((prev) => [...prev, memberToAddId]);
    setMemberToAddId("");
  };

  const moveMember = (index: number, delta: -1 | 1) => {
    const target = index + delta;
    if (target < 0 || target >= groupMemberIds.length) {
      return;
    }
    setGroupMemberIds((prev) => {
      const next = [...prev];
      const [moved] = next.splice(index, 1);
      next.splice(target, 0, moved);
      return next;
    });
  };

  const removeMember = (signerId: string) => {
    setGroupMemberIds((prev) => prev.filter((id) => id !== signerId));
  };

  const handleSaveGroup = async (e: React.FormEvent) => {
    e.preventDefault();
    setGroupError(null);
    if (!groupName.trim()) {
      setGroupError("Signer group name is required.");
      return;
    }
    const nonEmptyLinks = groupFooterLinks.filter((lk) => lk.label.trim() || lk.href.trim());
    for (const lk of nonEmptyLinks) {
      const urlErr = validateFooterLinkClient(lk.href);
      if (urlErr) {
        setGroupError(urlErr);
        return;
      }
    }

    setGroupSaving(true);
    try {
      const payload = {
        name: groupName.trim(),
        closing_default: groupClosing.trim() || "Warmly,",
        non_signing_names: parseNonSigningNames(groupNonSigning),
        footer_style: groupFooterStyle,
        footer_name: groupFooterName.trim(),
        footer_lines: parseLines(groupFooterLines),
        footer_links: nonEmptyLinks.map((lk) => ({
          label: lk.label.trim() || lk.href.trim(),
          href: lk.href.trim(),
          underline: Boolean(lk.underline),
        })),
        style_notes_md: groupStyleNotes,
        is_default: groupIsDefault,
        member_signer_ids: groupMemberIds,
      };
      if (editingGroupId) {
        const updated = await apiClient.updateSignerGroup(editingGroupId, payload);
        onNotify("ok", `Updated signer group "${updated.name}".`);
      } else {
        const created = await apiClient.createSignerGroup(payload);
        onNotify("ok", `Created signer group "${created.name}".`);
      }
      resetGroupForm();
      await onDataChanged();
    } catch (err) {
      const msg =
        err instanceof ApiError ? err.friendlyMessage : "Failed to save signer group.";
      setGroupError(msg);
      onNotify("err", msg);
    } finally {
      setGroupSaving(false);
    }
  };

  const handleDeleteGroup = async (groupId: string) => {
    setGroupError(null);
    try {
      await apiClient.deleteSignerGroup(groupId);
      if (editingGroupId === groupId) {
        resetGroupForm();
      }
      await onDataChanged();
      onNotify("ok", "Deleted signer group.");
    } catch (err) {
      const msg =
        err instanceof ApiError ? err.friendlyMessage : "Unable to delete signer group.";
      setGroupError(msg);
      onNotify("err", msg);
    }
  };

  const handleDeleteMedia = async (asset: MediaAsset) => {
    setMediaActionError(null);
    try {
      await apiClient.deleteMediaAsset(asset.id);
      await onDataChanged();
      onNotify("ok", `Deleted ${asset.asset_kind} asset.`);
    } catch (err) {
      const msg =
        err instanceof ApiError ? err.friendlyMessage : "Unable to delete media asset.";
      setMediaActionError(msg);
      onNotify("err", msg);
    }
  };

  const availableSignersToAdd = useMemo(
    () => signers.filter((s) => !groupMemberIds.includes(s.id)),
    [signers, groupMemberIds],
  );

  return (
    <section aria-label="Signers, signer groups, and media library" id="signersMediaView">
      <div className="signers-grid">
        {/* Signers Manager */}
        <div className="card" id="signersSection">
          <div className="section-head">
            <div>
              <h2 className="section-title">Signers ({signers.length})</h2>
              <p className="muted">
                Manage individual card signers, handwritten signature PNGs, and safe footer links.
              </p>
            </div>
            {editingSignerId ? (
              <button type="button" className="btn btn-sm" onClick={resetSignerForm}>
                + New Signer
              </button>
            ) : null}
          </div>

          {signerError ? (
            <div id="signerInlineError" className="error-state" role="alert" style={{ marginBottom: "0.75rem", textAlign: "left" }}>
              {signerError}
            </div>
          ) : null}

          <form onSubmit={handleSaveSigner} id="signerForm" style={{ marginBottom: "1rem" }}>
            <div className="form-grid" style={{ marginBottom: "0.65rem" }}>
              <div className="field">
                <label htmlFor="signerDisplayNameInput">Display name</label>
                <input
                  id="signerDisplayNameInput"
                  required
                  value={signerDisplayName}
                  onChange={(e) => setSignerDisplayName(e.target.value)}
                  placeholder="Alex Mercer"
                />
              </div>
              <div className="field">
                <label htmlFor="signerSignatureNameInput">Signature label (optional)</label>
                <input
                  id="signerSignatureNameInput"
                  value={signerSignatureName}
                  onChange={(e) => setSignerSignatureName(e.target.value)}
                  placeholder="Alex"
                />
              </div>
              <div className="field">
                <label htmlFor="signerTitleInput">Title (optional)</label>
                <input
                  id="signerTitleInput"
                  value={signerTitle}
                  onChange={(e) => setSignerTitle(e.target.value)}
                  placeholder="Principal Engineer"
                />
              </div>
              <div className="field">
                <label htmlFor="signerEmailInput">Email (optional)</label>
                <input
                  id="signerEmailInput"
                  type="email"
                  value={signerEmail}
                  onChange={(e) => setSignerEmail(e.target.value)}
                  placeholder="alex@example.com"
                />
              </div>
            </div>

            <div className="field" style={{ marginBottom: "0.65rem" }}>
              <label htmlFor="signerAssetSelect">Handwritten signature image (optional)</label>
              <select
                id="signerAssetSelect"
                value={signerAssetId}
                onChange={(e) => setSignerAssetId(e.target.value)}
              >
                <option value="">None (text signature only)</option>
                {signatureAssets.map((a) => (
                  <option key={a.id} value={a.id}>
                    {a.original_filename || a.id} ({a.width || "?"}x{a.height || "?"} px)
                  </option>
                ))}
              </select>
            </div>

            <div className="field" style={{ marginBottom: "0.65rem" }}>
              <label htmlFor="signerFooterLinesInput">Footer lines (one per line)</label>
              <textarea
                id="signerFooterLinesInput"
                rows={2}
                value={signerFooterLines}
                onChange={(e) => setSignerFooterLines(e.target.value)}
                placeholder="Boston, MA"
              />
            </div>

            <div style={{ marginBottom: "0.75rem" }}>
              <div className="section-head" style={{ marginBottom: "0.4rem" }}>
                <span className="muted" style={{ fontWeight: 600 }}>
                  Footer links (https:, http:, mailto:, tel: only)
                </span>
                <button
                  type="button"
                  id="addSignerLinkBtn"
                  className="btn btn-sm"
                  onClick={() =>
                    setSignerFooterLinks((prev) => [...prev, { label: "", href: "" }])
                  }
                >
                  + Add Link
                </button>
              </div>
              {signerFooterLinks.map((lk, idx) => (
                <div key={idx} className="link-row">
                  <input
                    aria-label={`Signer footer link ${idx + 1} label`}
                    placeholder="Label (e.g. Website)"
                    value={lk.label}
                    onChange={(e) =>
                      setSignerFooterLinks((prev) =>
                        prev.map((item, i) =>
                          i === idx ? { ...item, label: e.target.value } : item,
                        ),
                      )
                    }
                  />
                  <input
                    aria-label={`Signer footer link ${idx + 1} URL`}
                    placeholder="https://example.com or mailto:..."
                    value={lk.href}
                    onChange={(e) =>
                      setSignerFooterLinks((prev) =>
                        prev.map((item, i) =>
                          i === idx ? { ...item, href: e.target.value } : item,
                        ),
                      )
                    }
                  />
                  <button
                    type="button"
                    className="btn btn-sm btn-danger"
                    onClick={() =>
                      setSignerFooterLinks((prev) => prev.filter((_, i) => i !== idx))
                    }
                  >
                    Remove
                  </button>
                </div>
              ))}
            </div>

            <div className="btn-row">
              <button
                type="submit"
                id="saveSignerBtn"
                className="btn btn-primary btn-sm"
                disabled={signerSaving}
              >
                {signerSaving
                  ? "Saving..."
                  : editingSignerId
                    ? "Update Signer"
                    : "Create Signer"}
              </button>
              {editingSignerId ? (
                <button type="button" className="btn btn-sm" onClick={resetSignerForm}>
                  Cancel
                </button>
              ) : null}
            </div>
          </form>

          {loading && signers.length === 0 ? (
            <div className="loading-state" role="status">
              Loading signers...
            </div>
          ) : signers.length === 0 ? (
            <div className="empty-state">No signers configured yet.</div>
          ) : (
            <table className="data-table" id="signersTable">
              <thead>
                <tr>
                  <th>Name</th>
                  <th>Signature</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {signers.map((s) => (
                  <tr key={s.id} data-signer-id={s.id}>
                    <td>
                      <strong>{s.display_name}</strong>
                      {s.title ? <div className="muted">{s.title}</div> : null}
                    </td>
                    <td>
                      {s.signature_media_asset_id ? (
                        <img
                          src={resolveApiUrl(`api/media/${encodeURIComponent(s.signature_media_asset_id)}`)}
                          alt={`${s.display_name} signature`}
                          className="sig-thumb"
                        />
                      ) : (
                        <span className="muted">Text only</span>
                      )}
                    </td>
                    <td>
                      <div className="btn-row">
                        <button
                          type="button"
                          className="btn btn-sm"
                          onClick={() => editSigner(s)}
                        >
                          Edit
                        </button>
                        <button
                          type="button"
                          className="btn btn-sm btn-danger"
                          onClick={() => void handleDeleteSigner(s.id)}
                        >
                          Delete
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>

        {/* Signer Groups Manager */}
        <div className="card" id="signerGroupsSection">
          <div className="section-head">
            <div>
              <h2 className="section-title">Signer Groups ({signerGroups.length})</h2>
              <p className="muted">
                Combine ordered co-signers, optional non-signing family names, footers, and voice
                notes.
              </p>
            </div>
            {editingGroupId ? (
              <button type="button" className="btn btn-sm" onClick={resetGroupForm}>
                + New Group
              </button>
            ) : null}
          </div>

          {groupError ? (
            <div id="signerGroupInlineError" className="error-state" role="alert" style={{ marginBottom: "0.75rem", textAlign: "left" }}>
              {groupError}
            </div>
          ) : null}

          <form onSubmit={handleSaveGroup} id="signerGroupForm" style={{ marginBottom: "1rem" }}>
            <div className="form-grid" style={{ marginBottom: "0.65rem" }}>
              <div className="field">
                <label htmlFor="groupNameInput">Group name</label>
                <input
                  id="groupNameInput"
                  required
                  value={groupName}
                  onChange={(e) => setGroupName(e.target.value)}
                  placeholder="Alex & Jordan"
                />
              </div>
              <div className="field">
                <label htmlFor="groupClosingInput">Default closing</label>
                <input
                  id="groupClosingInput"
                  value={groupClosing}
                  onChange={(e) => setGroupClosing(e.target.value)}
                  placeholder="Warmly,"
                />
              </div>
              <div className="field">
                <label htmlFor="groupFooterStyleSelect">Footer style</label>
                <select
                  id="groupFooterStyleSelect"
                  value={groupFooterStyle}
                  onChange={(e) => setGroupFooterStyle(e.target.value)}
                >
                  <option value="personal">personal</option>
                  <option value="professional">professional</option>
                  <option value="none">none</option>
                </select>
              </div>
              <div className="field">
                <label htmlFor="groupFooterNameInput">Footer heading name</label>
                <input
                  id="groupFooterNameInput"
                  value={groupFooterName}
                  onChange={(e) => setGroupFooterName(e.target.value)}
                  placeholder="The Mercer Family"
                />
              </div>
            </div>

            {/* Ordered member selection with keyboard-operable Move Up / Move Down */}
            <div className="card-section" style={{ marginTop: "0.5rem", marginBottom: "0.7rem" }}>
              <label
                htmlFor="groupAddMemberSelect"
                style={{ display: "block", fontSize: "0.78rem", fontWeight: 600, marginBottom: "0.3rem" }}
              >
                Ordered signers in this group
              </label>
              <div className="search-bar" style={{ marginBottom: "0.5rem" }}>
                <select
                  id="groupAddMemberSelect"
                  className="search-input"
                  value={memberToAddId}
                  onChange={(e) => setMemberToAddId(e.target.value)}
                >
                  <option value="">Choose a signer to add...</option>
                  {availableSignersToAdd.map((s) => (
                    <option key={s.id} value={s.id}>
                      {s.display_name}
                    </option>
                  ))}
                </select>
                <button
                  type="button"
                  id="groupAddMemberBtn"
                  className="btn btn-sm"
                  disabled={!memberToAddId}
                  onClick={handleAddMemberToGroup}
                >
                  Add Signer
                </button>
              </div>

              {groupMemberIds.length === 0 ? (
                <p className="muted">No signers added to this group yet.</p>
              ) : (
                <ol id="groupOrderedMembersList" className="ordered-members-list">
                  {groupMemberIds.map((sid, idx) => {
                    const s = signersById.get(sid);
                    const label = s ? s.display_name : sid;
                    return (
                      <li key={sid} className="ordered-member-row" data-member-signer-id={sid}>
                        <span>
                          <strong>{idx + 1}.</strong> {label}
                        </span>
                        <div className="btn-row">
                          <button
                            type="button"
                            className="btn btn-sm"
                            aria-label={`Move ${label} up`}
                            disabled={idx === 0}
                            onClick={() => moveMember(idx, -1)}
                          >
                            ↑ Up
                          </button>
                          <button
                            type="button"
                            className="btn btn-sm"
                            aria-label={`Move ${label} down`}
                            disabled={idx === groupMemberIds.length - 1}
                            onClick={() => moveMember(idx, 1)}
                          >
                            ↓ Down
                          </button>
                          <button
                            type="button"
                            className="btn btn-sm btn-danger"
                            aria-label={`Remove ${label} from group`}
                            onClick={() => removeMember(sid)}
                          >
                            Remove
                          </button>
                        </div>
                      </li>
                    );
                  })}
                </ol>
              )}
            </div>

            <div className="form-grid" style={{ marginBottom: "0.65rem" }}>
              <div className="field">
                <label htmlFor="groupNonSigningInput">
                  Non-signing family names (comma-separated, optional)
                </label>
                <input
                  id="groupNonSigningInput"
                  value={groupNonSigning}
                  onChange={(e) => setGroupNonSigning(e.target.value)}
                  placeholder="Sam, Riley"
                />
              </div>
              <div className="field" style={{ justifyContent: "flex-end" }}>
                <label className="field-inline">
                  <input
                    id="groupDefaultCheckbox"
                    type="checkbox"
                    checked={groupIsDefault}
                    onChange={(e) => setGroupIsDefault(e.target.checked)}
                  />
                  Default signer group for new drafts
                </label>
              </div>
            </div>

            <div className="field" style={{ marginBottom: "0.65rem" }}>
              <label htmlFor="groupFooterLinesInput">Footer lines (one per line)</label>
              <textarea
                id="groupFooterLinesInput"
                rows={2}
                value={groupFooterLines}
                onChange={(e) => setGroupFooterLines(e.target.value)}
                placeholder="Boston, MA"
              />
            </div>

            <div style={{ marginBottom: "0.65rem" }}>
              <div className="section-head" style={{ marginBottom: "0.4rem" }}>
                <span className="muted" style={{ fontWeight: 600 }}>
                  Group footer links (https:, http:, mailto:, tel: only)
                </span>
                <button
                  type="button"
                  id="addGroupLinkBtn"
                  className="btn btn-sm"
                  onClick={() =>
                    setGroupFooterLinks((prev) => [...prev, { label: "", href: "" }])
                  }
                >
                  + Add Link
                </button>
              </div>
              {groupFooterLinks.map((lk, idx) => (
                <div key={idx} className="link-row">
                  <input
                    aria-label={`Group footer link ${idx + 1} label`}
                    placeholder="Label"
                    value={lk.label}
                    onChange={(e) =>
                      setGroupFooterLinks((prev) =>
                        prev.map((item, i) =>
                          i === idx ? { ...item, label: e.target.value } : item,
                        ),
                      )
                    }
                  />
                  <input
                    aria-label={`Group footer link ${idx + 1} URL`}
                    placeholder="https://example.com or mailto:..."
                    value={lk.href}
                    onChange={(e) =>
                      setGroupFooterLinks((prev) =>
                        prev.map((item, i) =>
                          i === idx ? { ...item, href: e.target.value } : item,
                        ),
                      )
                    }
                  />
                  <button
                    type="button"
                    className="btn btn-sm btn-danger"
                    onClick={() =>
                      setGroupFooterLinks((prev) => prev.filter((_, i) => i !== idx))
                    }
                  >
                    Remove
                  </button>
                </div>
              ))}
            </div>

            <div className="field" style={{ marginBottom: "0.75rem" }}>
              <label htmlFor="groupStyleNotesInput">
                Group writing-style notes (Markdown, optional override for AI drafting)
              </label>
              <textarea
                id="groupStyleNotesInput"
                rows={2}
                value={groupStyleNotes}
                onChange={(e) => setGroupStyleNotes(e.target.value)}
                placeholder="Write in plural first-person ('we/our') for joint family cards..."
              />
            </div>

            <div className="btn-row">
              <button
                type="submit"
                id="saveSignerGroupBtn"
                className="btn btn-primary btn-sm"
                disabled={groupSaving}
              >
                {groupSaving
                  ? "Saving..."
                  : editingGroupId
                    ? "Update Group"
                    : "Create Group"}
              </button>
              {editingGroupId ? (
                <button type="button" className="btn btn-sm" onClick={resetGroupForm}>
                  Cancel
                </button>
              ) : null}
            </div>
          </form>

          {signerGroups.length === 0 ? (
            <div className="empty-state">No signer groups configured yet.</div>
          ) : (
            <table className="data-table" id="signerGroupsTable">
              <thead>
                <tr>
                  <th>Group</th>
                  <th>Ordered Members</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {signerGroups.map((g) => (
                  <tr key={g.id} data-signer-group-id={g.id}>
                    <td>
                      <strong>{g.name}</strong>{" "}
                      {g.is_default ? <span className="pill pill-ok">Default</span> : null}
                      {g.non_signing_names.length > 0 ? (
                        <div className="muted">&amp; {g.non_signing_names.join(", ")}</div>
                      ) : null}
                    </td>
                    <td>
                      {g.members.length > 0
                        ? g.members.map((m) => m.display_name).join(" → ")
                        : "No signers"}
                    </td>
                    <td>
                      <div className="btn-row">
                        <button
                          type="button"
                          className="btn btn-sm"
                          onClick={() => editGroup(g)}
                        >
                          Edit
                        </button>
                        <button
                          type="button"
                          className="btn btn-sm btn-danger"
                          onClick={() => void handleDeleteGroup(g.id)}
                        >
                          Delete
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </div>

      {/* Media Library */}
      <div style={{ marginTop: "1rem" }}>
        <MediaUploadPanel
          onUploaded={() => {
            void onDataChanged();
          }}
          onNotify={onNotify}
        />

        <div className="card" id="mediaLibrarySection">
          <div className="section-head">
            <div>
              <h2 className="section-title">Workspace Media Library ({filteredMedia.length})</h2>
              <p className="muted">
                Sanitized photos and transparent signature images available for cards and signers.
              </p>
            </div>
            <div className="btn-row">
              {(["all", "photo", "signature"] as const).map((kind) => (
                <button
                  key={kind}
                  type="button"
                  className={`btn btn-sm ${mediaFilter === kind ? "btn-primary" : ""}`}
                  onClick={() => setMediaFilter(kind)}
                >
                  {kind === "all" ? "All" : kind === "photo" ? "Photos" : "Signatures"}
                </button>
              ))}
            </div>
          </div>

          {mediaActionError ? (
            <div id="mediaDeleteError" className="error-state" role="alert" style={{ marginBottom: "0.75rem", textAlign: "left" }}>
              {mediaActionError}
            </div>
          ) : null}

          {filteredMedia.length === 0 ? (
            <div className="empty-state">
              No {mediaFilter === "all" ? "media assets" : `${mediaFilter}s`} uploaded yet.
            </div>
          ) : (
            <div className="media-grid" id="mediaLibraryGrid">
              {filteredMedia.map((asset) => (
                <article key={asset.id} className="media-card" data-media-id={asset.id}>
                  <div className="media-thumb-wrap">
                    <img
                      src={resolveApiUrl(asset.content_url)}
                      alt={asset.alt_text || asset.original_filename || asset.asset_kind}
                      className="media-thumb-img"
                    />
                  </div>
                  <div className="media-card-meta">
                    <div className="btn-row" style={{ justifyContent: "space-between" }}>
                      <span className={`pill ${asset.asset_kind === "photo" ? "pill-info" : "pill-ok"}`}>
                        {asset.asset_kind}
                      </span>
                      <span className="muted">
                        {asset.width || "?"}x{asset.height || "?"} ·{" "}
                        {(asset.byte_size / 1024).toFixed(1)} KB
                      </span>
                    </div>
                    <div className="media-card-name">
                      {asset.original_filename || asset.id}
                    </div>
                    {asset.caption ? <div className="muted">{asset.caption}</div> : null}
                    <div className="btn-row" style={{ marginTop: "0.35rem" }}>
                      <button
                        type="button"
                        className="btn btn-sm btn-danger"
                        onClick={() => void handleDeleteMedia(asset)}
                      >
                        Delete
                      </button>
                    </div>
                  </div>
                </article>
              ))}
            </div>
          )}
        </div>
      </div>
    </section>
  );
};
