import React, { useEffect, useState } from "react";
import { ApiError, apiClient } from "../api/client";
import type { StudioConfig } from "../types/api";

interface SettingsViewProps {
  config: StudioConfig | null;
  onConfigReload: () => Promise<void>;
  onNotify: (kind: "ok" | "err" | "warn" | "info", text: string) => void;
}

export const SettingsView: React.FC<SettingsViewProps> = ({
  config,
  onConfigReload,
  onNotify,
}) => {
  const [name, setName] = useState("");
  const [fromName, setFromName] = useState("");
  const [fromEmail, setFromEmail] = useState("");
  const [defaultBcc, setDefaultBcc] = useState("");
  const [location, setLocation] = useState("");
  const [defaultFooter, setDefaultFooter] = useState("personal");
  const [writingStyle, setWritingStyle] = useState("");
  const [saving, setSaving] = useState(false);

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

  return (
    <section aria-label="Workspace settings" id="settingsView">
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
            <label htmlFor="wsWritingStyleInput">Workspace writing-style profile (Markdown)</label>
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

      <div className="card">
        <h3 className="section-title" style={{ marginBottom: "0.4rem" }}>
          LLM Backends
        </h3>
        <p className="muted">
          Configured backends in this workspace: <strong>{config?.llm_backend_count ?? 0}</strong>.
          When zero backends are configured, card composition works completely manually without
          requiring any external model service.
        </p>
      </div>
    </section>
  );
};
