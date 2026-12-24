import React, { useMemo } from "react";

export type PreviewMode = "desktop" | "mobile" | "plain";

export const PREVIEW_CSP_CONTENT =
  "default-src 'none'; img-src data:; style-src 'unsafe-inline';";

const CSP_META_TAG = `<meta http-equiv="Content-Security-Policy" content="${PREVIEW_CSP_CONTENT}" />`;

export function injectStrictPreviewCsp(rawHtml: string): string {
  const html = rawHtml || "";
  if (!html.trim()) {
    return `<!doctype html><html><head>${CSP_META_TAG}</head><body style="font-family:Georgia,serif;padding:24px;color:#596068;">Compose a card to preview it here.</body></html>`;
  }
  const headMatch = /<head(\s[^>]*)?>/i.exec(html);
  if (headMatch && headMatch.index !== undefined) {
    const insertAt = headMatch.index + headMatch[0].length;
    return `${html.slice(0, insertAt)}${CSP_META_TAG}${html.slice(insertAt)}`;
  }
  return `<!doctype html><html><head>${CSP_META_TAG}</head><body>${html}</body></html>`;
}

interface SandboxedPreviewProps {
  html: string;
  text: string;
  mode: PreviewMode;
  onModeChange: (mode: PreviewMode) => void;
  loading?: boolean;
  error?: string | null;
}

export const SandboxedPreview: React.FC<SandboxedPreviewProps> = ({
  html,
  text,
  mode,
  onModeChange,
  loading = false,
  error = null,
}) => {
  const safeSrcDoc = useMemo(() => injectStrictPreviewCsp(html), [html]);
  const iframeWidth = mode === "mobile" ? 390 : 604;

  return (
    <section className="card" aria-label="Live card preview">
      <div className="section-head">
        <div>
          <h2 className="section-title">Live Sandboxed Preview</h2>
          <p className="muted">
            Rendered inside an isolated iframe with scripts and external network requests disabled.
          </p>
        </div>
        <div className="mode-nav" role="tablist" aria-label="Preview viewport mode">
          <button
            type="button"
            role="tab"
            id="previewDesktopBtn"
            aria-selected={mode === "desktop"}
            className={`mode-btn ${mode === "desktop" ? "active" : ""}`}
            onClick={() => onModeChange("desktop")}
          >
            Desktop (604px)
          </button>
          <button
            type="button"
            role="tab"
            id="previewMobileBtn"
            aria-selected={mode === "mobile"}
            className={`mode-btn ${mode === "mobile" ? "active" : ""}`}
            onClick={() => onModeChange("mobile")}
          >
            Mobile (390px)
          </button>
          <button
            type="button"
            role="tab"
            id="previewPlainBtn"
            aria-selected={mode === "plain"}
            className={`mode-btn ${mode === "plain" ? "active" : ""}`}
            onClick={() => onModeChange("plain")}
          >
            Plain text
          </button>
        </div>
      </div>

      {error ? (
        <div className="error-state" role="alert">
          {error}
        </div>
      ) : null}

      {loading ? (
        <p className="muted" aria-live="polite" style={{ marginBottom: "0.5rem" }}>
          Updating preview...
        </p>
      ) : null}

      <div className="preview-frame-wrap">
        {mode === "plain" ? (
          <pre id="plainTextPreview" className="preview-plain">
            {text || "No plain-text preview generated yet."}
          </pre>
        ) : (
          <iframe
            id="cardPreviewIframe"
            title="Sandboxed email card preview"
            className="preview-iframe"
            sandbox=""
            srcDoc={safeSrcDoc}
            style={{ width: `${iframeWidth}px`, maxWidth: "100%" }}
          />
        )}
      </div>
    </section>
  );
};
