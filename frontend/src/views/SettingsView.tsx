import React, { useEffect, useMemo, useRef, useState } from "react";
import { ApiError, apiClient } from "../api/client";
import type { LLMBackend, LLMDriverType, SignerGroup, StudioConfig } from "../types/api";

interface SettingsViewProps {
  config: StudioConfig | null;
  signerGroups: SignerGroup[];
  llmBackends: LLMBackend[];
  onConfigReload: () => Promise<void>;
  onLlmBackendsChanged: () => Promise<void>;
  onSignerGroupsChanged: () => Promise<void>;
  onNotify: (kind: "ok" | "err" | "warn" | "info", text: string) => void;
}

const HTTP_DRIVER_OPTIONS: Array<{ value: LLMDriverType; label: string }> = [
  { value: "openai_compatible", label: "OpenAI-compatible HTTP API (OpenAI, Gemini, OpenRouter, Ollama, vLLM)" },
  { value: "anthropic", label: "Anthropic Messages API (HTTPS)" },
];

const LOCAL_CLI_DRIVER_OPTIONS: Array<{ value: LLMDriverType; label: string }> = [
  { value: "claude", label: "Local CLI: claude (solo mode only)" },
  { value: "agy", label: "Local CLI: agy (solo mode only)" },
  { value: "codex", label: "Local CLI: codex (solo mode only)" },
  { value: "opencode", label: "Local CLI: opencode (solo mode only)" },
  { value: "kiro-cli", label: "Local CLI: kiro-cli (solo mode only)" },
];

const LOCAL_CLI_SET = new Set<string>(LOCAL_CLI_DRIVER_OPTIONS.map((o) => o.value));

export const SettingsView: React.FC<SettingsViewProps> = ({
  config,
  signerGroups,
  llmBackends,
  onConfigReload,
  onLlmBackendsChanged,
  onSignerGroupsChanged,
  onNotify,
}) => {
  // Workspace profile fields
  const [name, setName] = useState("");
  const [fromName, setFromName] = useState("");
  const [fromEmail, setFromEmail] = useState("");
  const [defaultBcc, setDefaultBcc] = useState("");
  const [location, setLocation] = useState("");
  const [defaultFooter, setDefaultFooter] = useState("personal");
  const [writingStyle, setWritingStyle] = useState("");
  const [saving, setSaving] = useState(false);

  // Per-signer-group style override editor
  const [selectedStyleGroupId, setSelectedStyleGroupId] = useState("");
  const [groupStyleNotes, setGroupStyleNotes] = useState("");
  const [savingStyleOverride, setSavingStyleOverride] = useState(false);
  const [styleError, setStyleError] = useState<string | null>(null);
  const wsStyleFileRef = useRef<HTMLInputElement | null>(null);
  const groupStyleFileRef = useRef<HTMLInputElement | null>(null);

  // LLM Backend CRUD form
  const [editingBackendId, setEditingBackendId] = useState<string | null>(null);
  const [backendName, setBackendName] = useState("");
  const [backendDriver, setBackendDriver] = useState<LLMDriverType>("openai_compatible");
  const [backendModel, setBackendModel] = useState("");
  const [backendBaseUrl, setBackendBaseUrl] = useState("");
  const [backendApiKey, setBackendApiKey] = useState("");
  const [clearApiKey, setClearApiKey] = useState(false);
  const [backendIsDefault, setBackendIsDefault] = useState(false);
  const [backendEnabled, setBackendEnabled] = useState(true);
  const [backendBusy, setBackendBusy] = useState(false);
  const [backendError, setBackendError] = useState<string | null>(null);
  const [liveStatus, setLiveStatus] = useState("");

  const localCliAllowed = Boolean(
    config?.local_cli_allowed ?? config?.llm_capabilities?.local_cli_allowed ?? false,
  );
  const isSelectedDriverLocalCli = LOCAL_CLI_SET.has(backendDriver);

  const availableDrivers = useMemo(
    () => (localCliAllowed ? [...HTTP_DRIVER_OPTIONS, ...LOCAL_CLI_DRIVER_OPTIONS] : HTTP_DRIVER_OPTIONS),
    [localCliAllowed],
  );

  useEffect(() => {
    if (config) {
      setName(config.workspace_name);
      setFromName(config.from_name);
      setFromEmail(config.from_email);
      setDefaultBcc(config.default_bcc_email);
      setLocation(config.location);
      setDefaultFooter(config.default_footer || "personal");
      setWritingStyle(config.writing_style_md || "");
    }
  }, [config]);

  useEffect(() => {
    if (!localCliAllowed && LOCAL_CLI_SET.has(backendDriver)) {
      setBackendDriver("openai_compatible");
    }
  }, [localCliAllowed, backendDriver]);

  useEffect(() => {
    if (signerGroups.length === 0) {
      setSelectedStyleGroupId("");
      setGroupStyleNotes("");
      return;
    }
    const existing = signerGroups.find((g) => g.id === selectedStyleGroupId);
    if (existing) {
      setGroupStyleNotes(existing.style_notes_md || "");
    } else {
      const defGroup = signerGroups.find((g) => g.is_default) || signerGroups[0];
      setSelectedStyleGroupId(defGroup.id);
      setGroupStyleNotes(defGroup.style_notes_md || "");
    }
  }, [signerGroups, selectedStyleGroupId]);

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    try {
      await apiClient.updateWorkspace({
        name: name.trim(),
        from_name: fromName.trim(),
        from_email: fromEmail.trim(),
        default_bcc_email: defaultBcc.trim(),
        location: location.trim(),
        default_footer_key: defaultFooter,
        writing_style_md: writingStyle,
      });
      await onConfigReload();
      setLiveStatus("Saved workspace settings and writing-style profile.");
      onNotify("ok", "Saved workspace settings.");
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to save workspace settings.",
      );
    } finally {
      setSaving(false);
    }
  };

  const handleSaveGroupStyle = async () => {
    if (!selectedStyleGroupId) {
      return;
    }
    setSavingStyleOverride(true);
    setStyleError(null);
    try {
      await apiClient.updateSignerGroupStyleNotes(selectedStyleGroupId, groupStyleNotes);
      await onSignerGroupsChanged();
      setLiveStatus("Saved signer-group style override.");
      onNotify("ok", "Saved signer-group writing-style override.");
    } catch (err) {
      const msg =
        err instanceof ApiError ? err.friendlyMessage : "Failed to save signer-group style notes.";
      setStyleError(msg);
      onNotify("err", msg);
    } finally {
      setSavingStyleOverride(false);
    }
  };

  const handleImportMarkdown = async (
    file: File | null,
    targetGroupId?: string | null,
  ) => {
    if (!file) {
      return;
    }
    setStyleError(null);
    try {
      const res = await apiClient.importWritingStyleMarkdown(file, targetGroupId);
      if (targetGroupId) {
        setGroupStyleNotes(res.style_notes_md || "");
        await onSignerGroupsChanged();
        setLiveStatus("Imported signer-group style Markdown.");
        onNotify("ok", `Imported ${res.byte_size} bytes into signer-group style notes.`);
      } else {
        setWritingStyle(res.writing_style_md || "");
        await onConfigReload();
        setLiveStatus("Imported workspace writing-style Markdown.");
        onNotify("ok", `Imported ${res.byte_size} bytes into workspace writing-style profile.`);
      }
    } catch (err) {
      const msg =
        err instanceof ApiError ? err.friendlyMessage : "Failed to import Markdown style file.";
      setStyleError(msg);
      onNotify("err", msg);
    }
  };

  const handleExportMarkdown = async (targetGroupId?: string | null) => {
    setStyleError(null);
    try {
      const filename = await apiClient.downloadWritingStyleMarkdown(targetGroupId);
      onNotify("ok", `Downloaded ${filename}.`);
    } catch (err) {
      const msg =
        err instanceof ApiError ? err.friendlyMessage : "Failed to export Markdown style file.";
      setStyleError(msg);
      onNotify("err", msg);
    }
  };

  const resetBackendForm = () => {
    setEditingBackendId(null);
    setBackendName("");
    setBackendDriver("openai_compatible");
    setBackendModel("");
    setBackendBaseUrl("");
    setBackendApiKey("");
    setClearApiKey(false);
    setBackendIsDefault(llmBackends.length === 0);
    setBackendEnabled(true);
    setBackendError(null);
  };

  const startEditBackend = (b: LLMBackend) => {
    setEditingBackendId(b.id);
    setBackendName(b.name);
    setBackendDriver(b.driver_type as LLMDriverType);
    setBackendModel(b.model || "");
    setBackendBaseUrl(b.base_url || "");
    setBackendApiKey("");
    setClearApiKey(false);
    setBackendIsDefault(Boolean(b.is_default));
    setBackendEnabled(Boolean(b.enabled));
    setBackendError(null);
  };

  const handleSaveBackend = async (e: React.FormEvent) => {
    e.preventDefault();
    setBackendError(null);
    if (!backendName.trim()) {
      setBackendError("Enter a display name for this LLM backend.");
      return;
    }
    setBackendBusy(true);
    try {
      const payload = {
        name: backendName.trim(),
        driver_type: backendDriver,
        model: backendModel.trim(),
        base_url: isSelectedDriverLocalCli ? "" : backendBaseUrl.trim(),
        is_default: backendIsDefault,
        enabled: backendEnabled,
        ...(isSelectedDriverLocalCli
          ? {}
          : clearApiKey
            ? { clear_api_key: true }
            : backendApiKey.trim()
              ? { api_key: backendApiKey.trim() }
              : {}),
      };
      if (editingBackendId) {
        const res = await apiClient.updateLlmBackend(editingBackendId, payload);
        setLiveStatus(`Updated LLM backend "${res.backend.name}".`);
        onNotify("ok", `Updated LLM backend "${res.backend.name}".`);
      } else {
        const res = await apiClient.createLlmBackend(payload);
        setLiveStatus(`Added LLM backend "${res.backend.name}".`);
        onNotify("ok", `Added LLM backend "${res.backend.name}".`);
      }
      await onLlmBackendsChanged();
      resetBackendForm();
    } catch (err) {
      const msg =
        err instanceof ApiError ? err.friendlyMessage : "Failed to save LLM backend.";
      setBackendError(msg);
      onNotify("err", msg);
    } finally {
      setBackendBusy(false);
    }
  };

  const handleSetDefaultBackend = async (backend: LLMBackend) => {
    setBackendBusy(true);
    setBackendError(null);
    try {
      await apiClient.updateLlmBackend(backend.id, { is_default: true, enabled: true });
      await onLlmBackendsChanged();
      setLiveStatus(`Set "${backend.name}" as the workspace default LLM backend.`);
      onNotify("ok", `Default LLM backend set to "${backend.name}".`);
    } catch (err) {
      const msg =
        err instanceof ApiError ? err.friendlyMessage : "Failed to update default backend.";
      setBackendError(msg);
      onNotify("err", msg);
    } finally {
      setBackendBusy(false);
    }
  };

  const handleDeleteBackend = async (backend: LLMBackend) => {
    setBackendBusy(true);
    setBackendError(null);
    try {
      await apiClient.deleteLlmBackend(backend.id);
      if (editingBackendId === backend.id) {
        resetBackendForm();
      }
      await onLlmBackendsChanged();
      setLiveStatus(`Deleted LLM backend "${backend.name}".`);
      onNotify("ok", `Deleted LLM backend "${backend.name}".`);
    } catch (err) {
      const msg =
        err instanceof ApiError ? err.friendlyMessage : "Failed to delete LLM backend.";
      setBackendError(msg);
      onNotify("err", msg);
    } finally {
      setBackendBusy(false);
    }
  };

  return (
    <section aria-label="Workspace settings" id="settingsView">
      <div id="llmSettingsStatus" className="sr-only" aria-live="polite">
        {liveStatus}
      </div>

      {/* Workspace profile & writing-style profile */}
      <div className="card" style={{ marginBottom: "0.9rem" }}>
        <div className="section-head">
          <div>
            <h2 className="section-title">Workspace Profile &amp; Defaults</h2>
            <p className="muted">
              Configure sender identity, location, default footer, and workspace writing-style notes.
            </p>
          </div>
          <div className="btn-row">
            <span className={`pill ${config?.smtp_configured ? "pill-ok" : "pill-warn"}`}>
              SMTP: {config?.smtp_configured ? "Configured" : "Not configured"}
            </span>
            <span className="pill pill-neutral">
              Mode: {config?.mode || "unconfigured"}
            </span>
            <span className="pill pill-neutral">
              LLM Backends: {config?.llm_backend_count ?? 0}
            </span>
          </div>
        </div>

        <form onSubmit={handleSave} id="workspaceSettingsForm">
          <div className="form-grid" style={{ marginBottom: "0.8rem" }}>
            <div className="field">
              <label htmlFor="wsNameInput">Workspace name</label>
              <input id="wsNameInput" value={name} onChange={(e) => setName(e.target.value)} />
            </div>
            <div className="field">
              <label htmlFor="wsFromNameInput">Sender display name</label>
              <input
                id="wsFromNameInput"
                value={fromName}
                onChange={(e) => setFromName(e.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="wsFromEmailInput">Sender email</label>
              <input
                id="wsFromEmailInput"
                type="email"
                value={fromEmail}
                onChange={(e) => setFromEmail(e.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="wsBccInput">Default Bcc email</label>
              <input
                id="wsBccInput"
                type="email"
                value={defaultBcc}
                onChange={(e) => setDefaultBcc(e.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="wsLocationInput">Location (for card subtitles)</label>
              <input
                id="wsLocationInput"
                value={location}
                onChange={(e) => setLocation(e.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="wsFooterSelect">Default footer</label>
              <select
                id="wsFooterSelect"
                value={defaultFooter}
                onChange={(e) => setDefaultFooter(e.target.value)}
              >
                <option value="personal">personal</option>
                <option value="professional">professional</option>
                <option value="none">none</option>
              </select>
            </div>
          </div>

          <div className="field" style={{ marginBottom: "0.85rem" }}>
            <div className="section-head" style={{ marginBottom: "0.35rem" }}>
              <label htmlFor="wsWritingStyleInput">Workspace writing-style profile (Markdown)</label>
              {localCliAllowed ? (
                <div className="btn-row" id="wsStyleMarkdownIo">
                  <input
                    ref={wsStyleFileRef}
                    id="wsStyleImportInput"
                    type="file"
                    accept=".md,text/markdown,text/plain"
                    style={{ display: "none" }}
                    onChange={(e) => {
                      const f = e.target.files?.[0] || null;
                      e.target.value = "";
                      void handleImportMarkdown(f, null);
                    }}
                  />
                  <button
                    type="button"
                    id="wsStyleImportBtn"
                    className="btn btn-sm"
                    onClick={() => wsStyleFileRef.current?.click()}
                  >
                    Import .md
                  </button>
                  <button
                    type="button"
                    id="wsStyleExportBtn"
                    className="btn btn-sm"
                    onClick={() => void handleExportMarkdown(null)}
                  >
                    Export .md
                  </button>
                </div>
              ) : null}
            </div>
            <textarea
              id="wsWritingStyleInput"
              rows={5}
              value={writingStyle}
              onChange={(e) => setWritingStyle(e.target.value)}
              placeholder="Warm, concise notes in plain language..."
            />
          </div>

          <button type="submit" id="saveWorkspaceBtn" className="btn btn-primary" disabled={saving}>
            {saving ? "Saving..." : "Save Workspace Settings"}
          </button>
        </form>
      </div>

      {/* Per-signer-group writing-style override */}
      <div className="card" id="writingStyleSection" style={{ marginBottom: "0.9rem" }}>
        <div className="section-head">
          <div>
            <h3 className="section-title">Per-Signer-Group Writing-Style Overrides</h3>
            <p className="muted">
              Optional Markdown notes that refine or override the workspace writing style whenever
              a card is drafted for that signer group.
            </p>
          </div>
          {localCliAllowed && selectedStyleGroupId ? (
            <div className="btn-row" id="groupStyleMarkdownIo">
              <input
                ref={groupStyleFileRef}
                id="groupStyleImportInput"
                type="file"
                accept=".md,text/markdown,text/plain"
                style={{ display: "none" }}
                onChange={(e) => {
                  const f = e.target.files?.[0] || null;
                  e.target.value = "";
                  void handleImportMarkdown(f, selectedStyleGroupId);
                }}
              />
              <button
                type="button"
                id="groupStyleImportBtn"
                className="btn btn-sm"
                onClick={() => groupStyleFileRef.current?.click()}
              >
                Import Group .md
              </button>
              <button
                type="button"
                id="groupStyleExportBtn"
                className="btn btn-sm"
                onClick={() => void handleExportMarkdown(selectedStyleGroupId)}
              >
                Export Group .md
              </button>
            </div>
          ) : null}
        </div>

        {styleError ? (
          <div className="error-state" role="alert" style={{ marginBottom: "0.7rem" }}>
            {styleError}
          </div>
        ) : null}

        {signerGroups.length === 0 ? (
          <div className="empty-state">
            No signer groups configured yet. Create a signer group in Signers &amp; Media to add
            per-group writing-style overrides.
          </div>
        ) : (
          <div>
            <div className="field" style={{ marginBottom: "0.65rem", maxWidth: "360px" }}>
              <label htmlFor="styleOverrideGroupSelect">Signer group</label>
              <select
                id="styleOverrideGroupSelect"
                value={selectedStyleGroupId}
                onChange={(e) => {
                  const nextId = e.target.value;
                  setSelectedStyleGroupId(nextId);
                  const found = signerGroups.find((g) => g.id === nextId);
                  setGroupStyleNotes(found?.style_notes_md || "");
                }}
              >
                {signerGroups.map((g) => (
                  <option key={g.id} value={g.id}>
                    {g.name} ({g.members.length} signer{g.members.length === 1 ? "" : "s"})
                  </option>
                ))}
              </select>
            </div>
            <div className="field" style={{ marginBottom: "0.7rem" }}>
              <label htmlFor="styleOverrideNotesInput">
                Signer-group style override (Markdown)
              </label>
              <textarea
                id="styleOverrideNotesInput"
                rows={4}
                value={groupStyleNotes}
                onChange={(e) => setGroupStyleNotes(e.target.value)}
                placeholder="Write in warm plural 'we' voice with brief family updates..."
              />
            </div>
            <button
              type="button"
              id="saveStyleOverrideBtn"
              className="btn btn-primary btn-sm"
              disabled={savingStyleOverride}
              onClick={() => void handleSaveGroupStyle()}
            >
              {savingStyleOverride ? "Saving..." : "Save Signer-Group Style Override"}
            </button>
          </div>
        )}
      </div>

      {/* LLM Backends manager */}
      <div className="card" id="llmBackendsSection">
        <div className="section-head">
          <div>
            <h3 className="section-title">LLM Backends</h3>
            <p className="muted">
              Configure zero or more AI drafting backends for this workspace. API keys are encrypted
              at rest and never displayed after saving.
            </p>
          </div>
          {editingBackendId ? (
            <button
              type="button"
              id="cancelEditBackendBtn"
              className="btn btn-sm"
              onClick={resetBackendForm}
            >
              + New Backend
            </button>
          ) : null}
        </div>

        <div className="llm-notice" id="llmSettingsNotice">
          <strong>Privacy &amp; review notice:</strong> Calling any external HTTPS LLM API or
          cloud-backed CLI transmits the selected prompt context to that third-party provider.
          Generated variants only populate editable drafts and never send email or post socially on
          their own.
        </div>

        {backendError ? (
          <div id="llmBackendError" className="error-state" role="alert" style={{ marginBottom: "0.75rem" }}>
            {backendError}
          </div>
        ) : null}

        {llmBackends.length === 0 ? (
          <div id="llmBackendsEmpty" className="empty-state" style={{ marginBottom: "0.9rem" }}>
            No LLM backends configured yet. Card composition works completely manually until you add
            one below.
          </div>
        ) : (
          <table className="data-table" id="llmBackendsTable" style={{ marginBottom: "1rem" }}>
            <thead>
              <tr>
                <th>Name</th>
                <th>Driver</th>
                <th>Model</th>
                <th>Endpoint / Key</th>
                <th>Status</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              {llmBackends.map((b) => (
                <tr key={b.id} data-backend-id={b.id}>
                  <td>
                    <strong>{b.name}</strong>
                    {b.is_default ? (
                      <span className="pill pill-ok" style={{ marginLeft: "0.4rem" }}>
                        Default
                      </span>
                    ) : null}
                  </td>
                  <td>
                    <code>{b.driver_type}</code>
                  </td>
                  <td>{b.model || <span className="muted">(CLI default)</span>}</td>
                  <td>
                    {b.is_local_cli ? (
                      <span className="muted">Sandboxed local CLI</span>
                    ) : (
                      <div>
                        <div className="muted">{b.base_url}</div>
                        <span className={`pill ${b.has_api_key ? "pill-ok" : "pill-neutral"}`}>
                          {b.has_api_key ? "API key stored" : "No API key"}
                        </span>
                      </div>
                    )}
                  </td>
                  <td>
                    <span className={`pill ${b.enabled ? "pill-ok" : "pill-warn"}`}>
                      {b.enabled ? "Enabled" : "Disabled"}
                    </span>
                  </td>
                  <td className="btn-row">
                    {!b.is_default && b.enabled ? (
                      <button
                        type="button"
                        className="btn btn-sm"
                        disabled={backendBusy}
                        onClick={() => void handleSetDefaultBackend(b)}
                      >
                        Set Default
                      </button>
                    ) : null}
                    <button
                      type="button"
                      className="btn btn-sm"
                      disabled={backendBusy}
                      onClick={() => startEditBackend(b)}
                    >
                      Edit
                    </button>
                    <button
                      type="button"
                      className="btn btn-danger btn-sm"
                      disabled={backendBusy}
                      onClick={() => void handleDeleteBackend(b)}
                    >
                      Delete
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}

        <form onSubmit={handleSaveBackend} id="llmBackendForm">
          <h4 className="section-title" style={{ fontSize: "0.95rem", marginBottom: "0.55rem" }}>
            {editingBackendId ? "Edit LLM Backend" : "Add LLM Backend"}
          </h4>

          <div className="form-grid" style={{ marginBottom: "0.7rem" }}>
            <div className="field">
              <label htmlFor="llmBackendNameInput">Backend name</label>
              <input
                id="llmBackendNameInput"
                value={backendName}
                onChange={(e) => setBackendName(e.target.value)}
                placeholder="OpenAI Drafting or Local Claude"
                required
              />
            </div>

            <div className="field">
              <label htmlFor="llmBackendDriverSelect">Driver type</label>
              <select
                id="llmBackendDriverSelect"
                value={backendDriver}
                onChange={(e) => {
                  const next = e.target.value as LLMDriverType;
                  setBackendDriver(next);
                  if (next === "anthropic" && !backendBaseUrl.trim()) {
                    setBackendBaseUrl("https://api.anthropic.com");
                  }
                }}
              >
                {availableDrivers.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </div>

            <div className="field">
              <label htmlFor="llmBackendModelInput">
                Model {isSelectedDriverLocalCli ? "(optional)" : "(required)"}
              </label>
              <input
                id="llmBackendModelInput"
                value={backendModel}
                onChange={(e) => setBackendModel(e.target.value)}
                placeholder={
                  backendDriver === "anthropic"
                    ? "claude-sonnet-4-5"
                    : backendDriver === "openai_compatible"
                      ? "gpt-4o-mini"
                      : "Optional CLI model flag"
                }
                required={!isSelectedDriverLocalCli}
              />
            </div>

            {!isSelectedDriverLocalCli ? (
              <div className="field">
                <label htmlFor="llmBackendBaseUrlInput">Base URL</label>
                <input
                  id="llmBackendBaseUrlInput"
                  type="url"
                  value={backendBaseUrl}
                  onChange={(e) => setBackendBaseUrl(e.target.value)}
                  placeholder={
                    backendDriver === "anthropic"
                      ? "https://api.anthropic.com"
                      : "https://api.openai.com/v1"
                  }
                  required
                />
              </div>
            ) : null}

            {!isSelectedDriverLocalCli ? (
              <div className="field">
                <label htmlFor="llmBackendApiKeyInput">
                  API key {editingBackendId ? "(leave blank to keep stored key)" : ""}
                </label>
                <input
                  id="llmBackendApiKeyInput"
                  type="password"
                  autoComplete="new-password"
                  value={backendApiKey}
                  disabled={clearApiKey}
                  onChange={(e) => setBackendApiKey(e.target.value)}
                  placeholder={
                    editingBackendId
                      ? "Stored key preserved unless changed"
                      : backendDriver === "anthropic"
                        ? "sk-ant-..."
                        : "Optional for local Ollama; required for hosted APIs"
                  }
                />
                {editingBackendId && backendDriver === "openai_compatible" ? (
                  <label className="field-inline" style={{ marginTop: "0.3rem" }}>
                    <input
                      id="llmBackendClearKeyCheckbox"
                      type="checkbox"
                      checked={clearApiKey}
                      onChange={(e) => setClearApiKey(e.target.checked)}
                    />
                    Remove stored API key
                  </label>
                ) : null}
              </div>
            ) : null}
          </div>

          <div className="btn-row" style={{ marginBottom: "0.75rem" }}>
            <label className="field-inline">
              <input
                id="llmBackendDefaultCheckbox"
                type="checkbox"
                checked={backendIsDefault}
                onChange={(e) => setBackendIsDefault(e.target.checked)}
              />
              Set as workspace default
            </label>
            <label className="field-inline">
              <input
                id="llmBackendEnabledCheckbox"
                type="checkbox"
                checked={backendEnabled}
                onChange={(e) => setBackendEnabled(e.target.checked)}
              />
              Enabled
            </label>
          </div>

          <div className="btn-row">
            <button
              type="submit"
              id="saveLlmBackendBtn"
              className="btn btn-primary btn-sm"
              disabled={backendBusy}
            >
              {backendBusy
                ? "Saving..."
                : editingBackendId
                  ? "Update LLM Backend"
                  : "Add LLM Backend"}
            </button>
            {editingBackendId ? (
              <button
                type="button"
                className="btn btn-sm"
                onClick={resetBackendForm}
              >
                Cancel
              </button>
            ) : null}
          </div>
        </form>
      </div>
    </section>
  );
};
