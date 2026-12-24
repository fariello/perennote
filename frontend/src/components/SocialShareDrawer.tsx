import React, { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, apiClient, resolveApiUrl } from "../api/client";
import type {
  CardDraft,
  JobSseSnapshot,
  LinkedInConnectionStatus,
  LinkedInVisibility,
  PngRenderResult,
  PngSizePreset,
  ShareAssistPayload,
  ShareAssistPlatform,
  SocialPost,
} from "../types/api";

interface SocialShareDrawerProps {
  open: boolean;
  draftId: string | null;
  subject: string;
  onEnsureDraftSaved: () => Promise<CardDraft | null>;
  onActivityChanged: () => Promise<void>;
  onNotify: (kind: "ok" | "err" | "warn" | "info", text: string) => void;
  onClose: () => void;
}

const SHARE_PLATFORMS: Array<{ id: ShareAssistPlatform; label: string }> = [
  { id: "facebook_personal", label: "Facebook Personal" },
  { id: "linkedin_dm", label: "LinkedIn DM" },
  { id: "sms", label: "SMS" },
  { id: "whatsapp", label: "WhatsApp" },
];

function isSafeHttpUrl(raw: string | null | undefined): raw is string {
  if (!raw) {
    return false;
  }
  try {
    const parsed = new URL(raw);
    return parsed.protocol === "https:" || parsed.protocol === "http:";
  } catch {
    return false;
  }
}

export const SocialShareDrawer: React.FC<SocialShareDrawerProps> = ({
  open,
  draftId,
  subject,
  onEnsureDraftSaved,
  onActivityChanged,
  onNotify,
  onClose,
}) => {
  const [resolvedDraftId, setResolvedDraftId] = useState<string | null>(draftId);
  const [pngSize, setPngSize] = useState<PngSizePreset>("1200x630");
  // Default omit_private_footer to true for public social sharing (R-19).
  const [omitPrivateFooter, setOmitPrivateFooter] = useState(true);

  // PNG render SSE state
  const [renderBusy, setRenderBusy] = useState(false);
  const [renderStatus, setRenderStatus] = useState("");
  const [renderError, setRenderError] = useState<string | null>(null);
  const [renderedPng, setRenderedPng] = useState<PngRenderResult | null>(null);

  // Share Assist state
  const [shareAssist, setShareAssist] = useState<ShareAssistPayload | null>(null);
  const [selectedPlatform, setSelectedPlatform] =
    useState<ShareAssistPlatform>("facebook_personal");
  const [captionText, setCaptionText] = useState("");
  const [captionDirty, setCaptionDirty] = useState(false);
  const [logBusy, setLogBusy] = useState(false);
  const [logConfirmation, setLogConfirmation] = useState("");

  // LinkedIn official publishing state
  const [linkedinStatus, setLinkedinStatus] = useState<LinkedInConnectionStatus | null>(null);
  const [linkedinPosts, setLinkedinPosts] = useState<SocialPost[]>([]);
  const [linkedinVisibility, setLinkedinVisibility] =
    useState<LinkedInVisibility>("connections");
  const [linkedinConfirmChecked, setLinkedinConfirmChecked] = useState(false);
  const [linkedinBusy, setLinkedinBusy] = useState(false);
  const [linkedinProgress, setLinkedinProgress] = useState("");
  const [linkedinError, setLinkedinError] = useState<string | null>(null);

  // Live polite announcement region
  const [liveAnnouncement, setLiveAnnouncement] = useState("");

  const closeBtnRef = useRef<HTMLButtonElement | null>(null);
  const captionTextareaRef = useRef<HTMLTextAreaElement | null>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);
  const pngEventSourceRef = useRef<EventSource | null>(null);
  const linkedinEventSourceRef = useRef<EventSource | null>(null);
  const selectedPlatformRef = useRef<ShareAssistPlatform>(selectedPlatform);
  const captionDirtyRef = useRef<boolean>(captionDirty);
  const prevDraftIdRef = useRef<string | null>(draftId);
  const renderedPngRef = useRef<PngRenderResult | null>(renderedPng);

  useEffect(() => {
    selectedPlatformRef.current = selectedPlatform;
  }, [selectedPlatform]);

  useEffect(() => {
    captionDirtyRef.current = captionDirty;
  }, [captionDirty]);

  useEffect(() => {
    renderedPngRef.current = renderedPng;
  }, [renderedPng]);

  const closePngStream = useCallback(() => {
    if (pngEventSourceRef.current) {
      pngEventSourceRef.current.close();
      pngEventSourceRef.current = null;
    }
  }, []);

  const closeLinkedinStream = useCallback(() => {
    if (linkedinEventSourceRef.current) {
      linkedinEventSourceRef.current.close();
      linkedinEventSourceRef.current = null;
    }
  }, []);

  useEffect(() => {
    const prev = prevDraftIdRef.current;
    prevDraftIdRef.current = draftId;
    setResolvedDraftId(draftId);
    // When switching to a different draft (or resetting to a new unsaved draft),
    // clear stale PNG render / Share Assist / LinkedIn state from the prior draft.
    if (prev !== draftId && (prev !== null || draftId === null)) {
      closePngStream();
      closeLinkedinStream();
      setRenderedPng(null);
      setRenderStatus("");
      setRenderError(null);
      setRenderBusy(false);
      setShareAssist(null);
      setCaptionText("");
      setCaptionDirty(false);
      setLogConfirmation("");
      setLinkedinProgress("");
      setLinkedinError(null);
      setLinkedinConfirmChecked(false);
    }
  }, [draftId, closePngStream, closeLinkedinStream]);

  useEffect(() => {
    return () => {
      closePngStream();
      closeLinkedinStream();
    };
  }, [closePngStream, closeLinkedinStream]);

  // Focus management and Escape-to-close accessibility (E-04)
  useEffect(() => {
    if (!open) {
      closePngStream();
      closeLinkedinStream();
      if (previousFocusRef.current) {
        previousFocusRef.current.focus();
        previousFocusRef.current = null;
      }
      return;
    }

    previousFocusRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const focusTimer = window.setTimeout(() => {
      closeBtnRef.current?.focus();
    }, 10);

    const onKeyDown = (evt: KeyboardEvent) => {
      if (evt.key === "Escape") {
        evt.preventDefault();
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.clearTimeout(focusTimer);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [open, onClose, closePngStream, closeLinkedinStream]);

  const loadShareAssistAndLinkedIn = useCallback(
    async (
      activeId: string | null,
      omitFooter: boolean,
      pngAssetId?: string | null,
      opts?: { preserveDirtyCaption?: boolean },
    ) => {
      try {
        const liRes = await apiClient.getLinkedInStatus(activeId);
        setLinkedinStatus(liRes.connection);
        setLinkedinPosts(liRes.posts);
      } catch (err) {
        const msg =
          err instanceof ApiError
            ? err.friendlyMessage
            : "Could not load LinkedIn status.";
        setLinkedinError(msg);
      }

      if (!activeId) {
        setShareAssist(null);
        return;
      }

      try {
        const assist = await apiClient.getShareAssist(activeId, {
          omit_private_footer: omitFooter,
          media_asset_id: pngAssetId || undefined,
        });
        setShareAssist(assist);
        if (!opts?.preserveDirtyCaption || !captionDirtyRef.current) {
          setCaptionText(assist.captions[selectedPlatformRef.current] || "");
          setCaptionDirty(false);
        }
      } catch (err) {
        const msg =
          err instanceof ApiError
            ? err.friendlyMessage
            : "Could not load Share Assist captions.";
        setLiveAnnouncement(msg);
      }
    },
    [],
  );

  // Load Share Assist & LinkedIn status whenever drawer opens, draft changes, or omitPrivateFooter changes
  useEffect(() => {
    if (!open) {
      return;
    }
    setLogConfirmation("");
    setLinkedinError(null);
    setLinkedinConfirmChecked(false);
    const matchingPngId =
      renderedPngRef.current && renderedPngRef.current.card_draft_id === resolvedDraftId
        ? renderedPngRef.current.media_asset_id
        : null;
    void loadShareAssistAndLinkedIn(resolvedDraftId, omitPrivateFooter, matchingPngId);
  }, [open, resolvedDraftId, omitPrivateFooter, loadShareAssistAndLinkedIn]);

  // Update editable caption when user switches Share Assist platform
  const handleSelectPlatform = (platform: ShareAssistPlatform) => {
    setSelectedPlatform(platform);
    setCaptionDirty(false);
    if (shareAssist && shareAssist.captions[platform] !== undefined) {
      setCaptionText(shareAssist.captions[platform]);
    }
  };

  const ensureDraftId = async (): Promise<string | null> => {
    if (resolvedDraftId) {
      return resolvedDraftId;
    }
    const saved = await onEnsureDraftSaved();
    if (!saved) {
      return null;
    }
    setResolvedDraftId(saved.id);
    return saved.id;
  };

  const handleRenderPng = async () => {
    closePngStream();
    setRenderBusy(true);
    setRenderError(null);
    setRenderStatus("Preparing card draft for isolated PNG render...");
    setLiveAnnouncement("Starting isolated Card-to-PNG render.");

    const activeId = await ensureDraftId();
    if (!activeId) {
      setRenderBusy(false);
      setRenderStatus("");
      setRenderError("Save the card draft with a recipient before rendering a PNG.");
      return;
    }

    try {
      const job = await apiClient.enqueuePngRender(activeId, {
        size: pngSize,
        omit_private_footer: omitPrivateFooter,
      });
      setRenderStatus(`Render job ${job.status}...`);

      const es = apiClient.openJobEventSource(job.id);
      pngEventSourceRef.current = es;

      const handleTerminal = async (snap: JobSseSnapshot) => {
        closePngStream();
        try {
          const finalSnap =
            snap.result && Object.keys(snap.result).length > 0
              ? snap
              : await apiClient.getJobStatus(job.id);
          if (finalSnap.status === "succeeded" && finalSnap.result) {
            const res = finalSnap.result as unknown as PngRenderResult;
            setRenderedPng(res);
            setRenderStatus(
              `Rendered ${res.width}x${res.height} PNG (${Math.round((res.byte_size || 0) / 1024)} KB).`,
            );
            setRenderError(null);
            setLiveAnnouncement(
              `Card PNG rendered at ${res.width} by ${res.height} pixels.`,
            );
            await loadShareAssistAndLinkedIn(activeId, omitPrivateFooter, res.media_asset_id, {
              preserveDirtyCaption: true,
            });
          } else {
            const errText =
              finalSnap.error ||
              (finalSnap.status === "timed_out"
                ? "PNG render timed out. Retry or simplify card media."
                : "PNG render failed. Retry to try again.");
            setRenderError(errText);
            setRenderStatus(`Render ${finalSnap.status}.`);
            setLiveAnnouncement(errText);
          }
        } catch (fetchErr) {
          const msg =
            fetchErr instanceof ApiError
              ? fetchErr.friendlyMessage
              : "Could not read final PNG render status.";
          setRenderError(msg);
          setRenderStatus("Render status check failed.");
          setLiveAnnouncement(msg);
        } finally {
          setRenderBusy(false);
        }
      };

      es.addEventListener("status", (evt: Event) => {
        const msgEvt = evt as MessageEvent<string>;
        try {
          const snap = JSON.parse(msgEvt.data) as JobSseSnapshot;
          setRenderStatus(`Render status: ${snap.status}`);
          if (snap.terminal) {
            void handleTerminal(snap);
          }
        } catch {
          // Ignore malformed SSE payload
        }
      });

      es.onerror = () => {
        closePngStream();
        void (async () => {
          try {
            const polled = await apiClient.getJobStatus(job.id);
            if (polled.terminal) {
              await handleTerminal(polled);
              return;
            }
            setRenderError("Live render status stream interrupted. Retry to check again.");
            setRenderStatus("Status stream interrupted.");
          } catch {
            setRenderError("Live render status stream interrupted. Retry to check again.");
            setRenderStatus("Status stream interrupted.");
          } finally {
            setRenderBusy(false);
          }
        })();
      };
    } catch (err) {
      closePngStream();
      const msg =
        err instanceof ApiError ? err.friendlyMessage : "Failed to enqueue PNG render.";
      setRenderError(msg);
      setRenderStatus("PNG render could not start.");
      setLiveAnnouncement(msg);
      setRenderBusy(false);
    }
  };

  const activePngAssetId =
    (renderedPng && renderedPng.card_draft_id === resolvedDraftId
      ? renderedPng.media_asset_id
      : null) ||
    shareAssist?.png_media_asset_id ||
    null;
  const activePngDownloadUrl = activePngAssetId
    ? resolveApiUrl(`api/png-renders/${encodeURIComponent(activePngAssetId)}`)
    : null;

  const handleDownloadPng = async () => {
    if (!activePngAssetId) {
      return;
    }
    try {
      const { blob, filename } = await apiClient.fetchPngRenderBlob(activePngAssetId);
      const objUrl = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = objUrl;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.setTimeout(() => URL.revokeObjectURL(objUrl), 1000);
      setLiveAnnouncement(`Downloaded ${filename}.`);
    } catch (err) {
      const msg =
        err instanceof ApiError ? err.friendlyMessage : "Failed to download rendered PNG.";
      setLiveAnnouncement(msg);
      onNotify("err", msg);
    }
  };

  const handleCopyPng = async () => {
    if (!activePngAssetId) {
      return;
    }
    try {
      const { blob } = await apiClient.fetchPngRenderBlob(activePngAssetId);
      if (
        typeof navigator !== "undefined" &&
        navigator.clipboard &&
        typeof navigator.clipboard.write === "function" &&
        typeof ClipboardItem !== "undefined"
      ) {
        await navigator.clipboard.write([new ClipboardItem({ "image/png": blob })]);
        setLiveAnnouncement("Copied card PNG image to clipboard.");
        onNotify("ok", "Copied card PNG image to clipboard.");
        return;
      }
      // Graceful fallback when Clipboard image API is unavailable
      await handleDownloadPng();
      setLiveAnnouncement(
        "Clipboard image copy is unavailable in this browser; downloaded the PNG file instead.",
      );
      onNotify(
        "info",
        "Clipboard image copy is unavailable in this browser; downloaded the PNG file instead.",
      );
    } catch {
      await handleDownloadPng();
      setLiveAnnouncement(
        "Clipboard image copy was declined; downloaded the PNG file instead.",
      );
    }
  };

  const handleCopyCaption = async () => {
    if (!captionText.trim()) {
      return;
    }
    try {
      if (
        typeof navigator !== "undefined" &&
        navigator.clipboard &&
        typeof navigator.clipboard.writeText === "function"
      ) {
        await navigator.clipboard.writeText(captionText);
        setLiveAnnouncement("Copied Share Assist caption to clipboard.");
        onNotify("ok", "Copied Share Assist caption to clipboard.");
        return;
      }
    } catch {
      // Fall through to text selection fallback
    }
    if (captionTextareaRef.current) {
      captionTextareaRef.current.focus();
      captionTextareaRef.current.select();
    }
    setLiveAnnouncement(
      "Clipboard API unavailable; caption text has been selected so you can press Ctrl+C or Cmd+C.",
    );
  };

  const handleLogShareAssist = async () => {
    setLogBusy(true);
    setLogConfirmation("");
    try {
      const activeId = await ensureDraftId();
      if (!activeId) {
        setLiveAnnouncement("Save the draft with a recipient before logging a share.");
        return;
      }
      await apiClient.logShareAssist({
        card_draft_id: activeId,
        media_asset_id: activePngAssetId,
        platform: selectedPlatform,
        caption: captionText,
        recipient_person_ids: shareAssist?.recipient_person_ids || [],
      });
      await onActivityChanged();
      const label =
        SHARE_PLATFORMS.find((p) => p.id === selectedPlatform)?.label || selectedPlatform;
      const msg = `Logged manual ${label} share to recipient timeline.`;
      setLogConfirmation(msg);
      setLiveAnnouncement(msg);
      onNotify("ok", msg);
    } catch (err) {
      const msg =
        err instanceof ApiError ? err.friendlyMessage : "Failed to log manual share.";
      setLiveAnnouncement(msg);
      onNotify("err", msg);
    } finally {
      setLogBusy(false);
    }
  };

  const handleConnectLinkedIn = async () => {
    setLinkedinBusy(true);
    setLinkedinError(null);
    try {
      const res = await apiClient.startLinkedInConnect();
      setLiveAnnouncement("Opening LinkedIn OAuth authorization page.");
      if (isSafeHttpUrl(res.authorize_url)) {
        window.open(res.authorize_url, "_blank", "noopener,noreferrer");
      }
    } catch (err) {
      const msg =
        err instanceof ApiError
          ? err.friendlyMessage
          : "Could not start LinkedIn OAuth connection.";
      setLinkedinError(msg);
      setLiveAnnouncement(msg);
    } finally {
      setLinkedinBusy(false);
    }
  };

  const handleDisconnectLinkedIn = async () => {
    setLinkedinBusy(true);
    setLinkedinError(null);
    try {
      const res = await apiClient.disconnectLinkedIn();
      setLinkedinStatus(res.connection);
      setLiveAnnouncement("Disconnected LinkedIn account.");
      onNotify("ok", "Disconnected LinkedIn account from this workspace.");
    } catch (err) {
      const msg =
        err instanceof ApiError
          ? err.friendlyMessage
          : "Failed to disconnect LinkedIn account.";
      setLinkedinError(msg);
      setLiveAnnouncement(msg);
    } finally {
      setLinkedinBusy(false);
    }
  };

  const handlePublishLinkedIn = async () => {
    if (!linkedinConfirmChecked) {
      setLinkedinError("Check the confirmation box before publishing to LinkedIn.");
      return;
    }
    const activeId = await ensureDraftId();
    if (!activeId) {
      setLinkedinError("Save the card draft before publishing to LinkedIn.");
      return;
    }
    if (!captionText.trim()) {
      setLinkedinError("Enter a post caption before publishing to LinkedIn.");
      return;
    }

    closeLinkedinStream();
    setLinkedinBusy(true);
    setLinkedinError(null);
    setLinkedinProgress("Queueing LinkedIn publish job...");
    setLiveAnnouncement("Queueing LinkedIn publish job.");

    try {
      const created = await apiClient.publishToLinkedIn({
        card_draft_id: activeId,
        media_asset_id: activePngAssetId,
        caption: captionText.trim(),
        visibility: linkedinVisibility,
        recipient_person_ids: shareAssist?.recipient_person_ids || [],
        confirm_publish: true,
      });
      setLinkedinPosts((prev) => [created.social_post, ...prev]);
      setLinkedinProgress(`LinkedIn publish ${created.job.status}...`);

      const es = apiClient.openJobEventSource(created.job.id);
      linkedinEventSourceRef.current = es;

      const handleTerminal = async (snap: JobSseSnapshot) => {
        closeLinkedinStream();
        try {
          const refreshed = await apiClient.getLinkedInStatus(activeId);
          setLinkedinStatus(refreshed.connection);
          setLinkedinPosts(refreshed.posts);
          if (snap.status === "succeeded") {
            await onActivityChanged();
            setLinkedinProgress("Published to LinkedIn and logged to timeline.");
            setLinkedinConfirmChecked(false);
            setLiveAnnouncement("Published card to LinkedIn.");
            onNotify("ok", "Published card to LinkedIn.");
          } else {
            const errText = snap.error || `LinkedIn publish ${snap.status}.`;
            setLinkedinError(errText);
            setLinkedinProgress(`Publish ${snap.status}.`);
            setLiveAnnouncement(errText);
          }
        } catch (refreshErr) {
          const msg =
            refreshErr instanceof ApiError
              ? refreshErr.friendlyMessage
              : "Could not refresh LinkedIn publish status.";
          setLinkedinError(msg);
        } finally {
          setLinkedinBusy(false);
        }
      };

      es.addEventListener("status", (evt: Event) => {
        const msgEvt = evt as MessageEvent<string>;
        try {
          const snap = JSON.parse(msgEvt.data) as JobSseSnapshot;
          setLinkedinProgress(`LinkedIn publish: ${snap.status}`);
          if (snap.terminal) {
            void handleTerminal(snap);
          }
        } catch {
          // Ignore malformed event
        }
      });

      es.onerror = () => {
        closeLinkedinStream();
        void (async () => {
          try {
            const polled = await apiClient.getJobStatus(created.job.id);
            if (polled.terminal) {
              await handleTerminal(polled);
              return;
            }
            setLinkedinError("LinkedIn publish status stream disconnected.");
          } catch {
            setLinkedinError("LinkedIn publish status stream disconnected.");
          } finally {
            setLinkedinBusy(false);
          }
        })();
      };
    } catch (err) {
      closeLinkedinStream();
      const msg =
        err instanceof ApiError ? err.friendlyMessage : "Failed to publish to LinkedIn.";
      setLinkedinError(msg);
      setLinkedinProgress("");
      setLiveAnnouncement(msg);
      setLinkedinBusy(false);
    }
  };

  if (!open) {
    return null;
  }

  return (
    <div
      className="drawer-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="socialShareDrawerTitle"
      id="socialShareDrawer"
      onClick={(e) => {
        if (e.target === e.currentTarget) {
          onClose();
        }
      }}
    >
      <div className="drawer-panel">
        <div className="section-head" style={{ marginBottom: "0.75rem" }}>
          <div>
            <h2 id="socialShareDrawerTitle" className="section-title">
              Social &amp; Share Assist
            </h2>
            <p className="muted">{subject || "(untitled card)"}</p>
          </div>
          <button
            ref={closeBtnRef}
            type="button"
            id="closeSocialShareDrawerBtn"
            className="btn btn-sm"
            onClick={onClose}
          >
            Close
          </button>
        </div>

        <div
          id="socialShareLiveRegion"
          className="sr-only"
          aria-live="polite"
          role="status"
        >
          {liveAnnouncement}
        </div>

        {/* Section 1: Isolated Card-to-PNG Rendering */}
        <section className="drawer-section" aria-labelledby="pngRenderHeading">
          <h3 id="pngRenderHeading" className="section-title" style={{ fontSize: "0.96rem", marginBottom: "0.5rem" }}>
            1. Render Card to PNG (Isolated Chromium)
          </h3>

          <div className="form-grid" style={{ marginBottom: "0.65rem" }}>
            <div className="field">
              <label htmlFor="pngSizeSelect">PNG image size</label>
              <select
                id="pngSizeSelect"
                value={pngSize}
                disabled={renderBusy}
                onChange={(e) => setPngSize(e.target.value as PngSizePreset)}
              >
                <option value="1200x630">1200x630 — Landscape (LinkedIn / Facebook)</option>
                <option value="1080x1080">1080x1080 — Square (Social Feed)</option>
              </select>
            </div>
            <div className="field" style={{ justifyContent: "flex-end" }}>
              <label className="field-inline" htmlFor="omitPrivateFooterCheckbox">
                <input
                  id="omitPrivateFooterCheckbox"
                  type="checkbox"
                  checked={omitPrivateFooter}
                  disabled={renderBusy}
                  onChange={(e) => setOmitPrivateFooter(e.target.checked)}
                />
                Omit private email &amp; phone footer lines (recommended for public sharing)
              </label>
            </div>
          </div>

          <p className="muted" style={{ marginBottom: "0.65rem" }}>
            When checked, personal email addresses and phone numbers are stripped from the rendered
            PNG footer and Share Assist captions before you share outside email.
          </p>

          <div className="btn-row" style={{ marginBottom: "0.65rem" }}>
            <button
              type="button"
              id="renderPngBtn"
              className="btn btn-primary btn-sm"
              disabled={renderBusy}
              onClick={() => void handleRenderPng()}
            >
              {renderBusy ? "Rendering PNG..." : `Render ${pngSize} PNG`}
            </button>
            {activePngAssetId ? (
              <>
                <button
                  type="button"
                  id="downloadPngBtn"
                  className="btn btn-sm"
                  onClick={() => void handleDownloadPng()}
                >
                  Download PNG
                </button>
                <button
                  type="button"
                  id="copyPngBtn"
                  className="btn btn-sm"
                  onClick={() => void handleCopyPng()}
                >
                  Copy PNG
                </button>
              </>
            ) : null}
          </div>

          {renderStatus ? (
            <div
              id="pngRenderStatusBox"
              className="llm-progress-box"
              role="status"
              aria-live="polite"
            >
              <strong>{renderStatus}</strong>
            </div>
          ) : null}

          {renderError ? (
            <div
              id="pngRenderErrorBox"
              className="error-state"
              role="alert"
              style={{ marginTop: "0.55rem", textAlign: "left" }}
            >
              <p style={{ marginBottom: "0.45rem" }}>{renderError}</p>
              <button
                type="button"
                id="retryPngRenderBtn"
                className="btn btn-sm btn-primary"
                disabled={renderBusy}
                onClick={() => void handleRenderPng()}
              >
                Retry Render
              </button>
            </div>
          ) : null}

          {activePngDownloadUrl ? (
            <div className="png-preview-box" id="pngPreviewBox">
              <img
                id="renderedPngPreviewImg"
                src={activePngDownloadUrl}
                alt={`Rendered card PNG (${renderedPng?.size || pngSize})`}
                className="png-preview-img"
              />
            </div>
          ) : null}
        </section>

        {/* Section 2: Universal Share Assist */}
        <section className="drawer-section" aria-labelledby="shareAssistHeading">
          <h3 id="shareAssistHeading" className="section-title" style={{ fontSize: "0.96rem", marginBottom: "0.45rem" }}>
            2. Share Assist (Facebook Personal, LinkedIn DM, SMS, WhatsApp)
          </h3>

          <div className="llm-notice" id="shareAssistHonestLimitsNotice">
            {shareAssist?.honest_limits_notice ||
              "Share Assist prepares copy-ready captions and rendered PNG cards without unofficial browser scraping or automation. After you share manually, click 'Log as shared' to record the touchpoint."}
          </div>

          <div
            className="btn-row"
            role="tablist"
            aria-label="Share Assist platform captions"
            style={{ marginBottom: "0.65rem" }}
          >
            {SHARE_PLATFORMS.map((p) => (
              <button
                key={p.id}
                type="button"
                role="tab"
                id={`sharePlatformTab-${p.id}`}
                aria-selected={selectedPlatform === p.id}
                className={`btn btn-sm ${selectedPlatform === p.id ? "btn-primary" : ""}`}
                onClick={() => handleSelectPlatform(p.id)}
              >
                {p.label}
              </button>
            ))}
          </div>

          <div className="field" style={{ marginBottom: "0.6rem" }}>
            <label htmlFor="shareAssistCaptionTextarea">Tailored share caption</label>
            <textarea
              ref={captionTextareaRef}
              id="shareAssistCaptionTextarea"
              rows={5}
              value={captionText}
              onChange={(e) => {
                setCaptionText(e.target.value);
                setCaptionDirty(true);
              }}
              placeholder="Write or tailor your share caption..."
            />
          </div>

          <div className="btn-row" style={{ marginBottom: "0.7rem" }}>
            <button
              type="button"
              id="copyShareCaptionBtn"
              className="btn btn-sm"
              disabled={!captionText.trim()}
              onClick={() => void handleCopyCaption()}
            >
              Copy Caption
            </button>
            <button
              type="button"
              id="logShareAssistBtn"
              className="btn btn-primary btn-sm"
              disabled={logBusy}
              onClick={() => void handleLogShareAssist()}
            >
              {logBusy ? "Logging..." : "Log as shared"}
            </button>
          </div>

          {logConfirmation ? (
            <div
              id="shareAssistLogConfirmation"
              className="pill pill-ok"
              role="status"
              aria-live="polite"
              style={{ marginBottom: "0.6rem", display: "inline-block" }}
            >
              {logConfirmation}
            </div>
          ) : null}

          {shareAssist && shareAssist.recipients.length > 0 ? (
            <div id="shareAssistProfileLinks" style={{ marginTop: "0.5rem" }}>
              <div className="muted" style={{ fontWeight: 600, marginBottom: "0.3rem" }}>
                Recipient profile links
              </div>
              {shareAssist.recipients.map((rec) => (
                <div key={rec.person_id} style={{ marginBottom: "0.35rem" }}>
                  <strong>{rec.name}:</strong>{" "}
                  {rec.profile_links.length === 0 ? (
                    <span className="muted">No profile URLs saved</span>
                  ) : (
                    rec.profile_links.map((lk, idx) =>
                      isSafeHttpUrl(lk.url) ? (
                        <a
                          key={`${rec.person_id}-${idx}`}
                          href={lk.url}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="btn btn-sm"
                          style={{ marginRight: "0.35rem", display: "inline-block" }}
                        >
                          Open {lk.label}
                        </a>
                      ) : lk.blocked_unsafe ? (
                        <span
                          key={`${rec.person_id}-${idx}`}
                          className="pill pill-warn"
                          style={{ marginRight: "0.35rem" }}
                        >
                          Blocked unsafe {lk.label} URL
                        </span>
                      ) : null,
                    )
                  )}
                </div>
              ))}
            </div>
          ) : null}
        </section>

        {/* Section 3: Official LinkedIn Publishing (w_member_social) */}
        <section className="drawer-section" aria-labelledby="linkedinPublishHeading">
          <div className="section-head" style={{ marginBottom: "0.45rem" }}>
            <h3 id="linkedinPublishHeading" className="section-title" style={{ fontSize: "0.96rem" }}>
              3. LinkedIn Official Publish (w_member_social)
            </h3>
            <span
              id="linkedinConnectionBadge"
              className={`pill ${linkedinStatus?.connected ? "pill-ok" : "pill-warn"}`}
            >
              {linkedinStatus?.connected
                ? `Connected${linkedinStatus.member_name ? `: ${linkedinStatus.member_name}` : ""}`
                : linkedinStatus?.configured
                  ? "Not connected"
                  : "OAuth not configured"}
            </span>
          </div>

          <div className="btn-row" style={{ marginBottom: "0.65rem" }}>
            {linkedinStatus?.connected ? (
              <button
                type="button"
                id="disconnectLinkedInBtn"
                className="btn btn-danger btn-sm"
                disabled={linkedinBusy}
                onClick={() => void handleDisconnectLinkedIn()}
              >
                Disconnect LinkedIn
              </button>
            ) : (
              <button
                type="button"
                id="connectLinkedInBtn"
                className="btn btn-sm"
                disabled={linkedinBusy || !linkedinStatus?.configured}
                onClick={() => void handleConnectLinkedIn()}
              >
                Connect LinkedIn
              </button>
            )}
          </div>

          <div className="form-grid" style={{ marginBottom: "0.6rem" }}>
            <div className="field">
              <label htmlFor="linkedinVisibilitySelect">LinkedIn post visibility</label>
              <select
                id="linkedinVisibilitySelect"
                value={linkedinVisibility}
                disabled={linkedinBusy || !linkedinStatus?.connected}
                onChange={(e) => setLinkedinVisibility(e.target.value as LinkedInVisibility)}
              >
                <option value="connections">Connections only</option>
                <option value="public">Public (Anyone)</option>
              </select>
            </div>
            <div className="field" style={{ justifyContent: "flex-end" }}>
              <label className="field-inline" htmlFor="linkedinConfirmCheckbox">
                <input
                  id="linkedinConfirmCheckbox"
                  type="checkbox"
                  checked={linkedinConfirmChecked}
                  disabled={linkedinBusy || !linkedinStatus?.connected}
                  onChange={(e) => setLinkedinConfirmChecked(e.target.checked)}
                />
                I reviewed the caption and PNG and confirm publishing to LinkedIn
              </label>
            </div>
          </div>

          <div className="btn-row" style={{ marginBottom: "0.55rem" }}>
            <button
              type="button"
              id="publishLinkedInBtn"
              className="btn btn-primary btn-sm"
              disabled={
                linkedinBusy || !linkedinStatus?.connected || !linkedinConfirmChecked
              }
              onClick={() => void handlePublishLinkedIn()}
            >
              {linkedinBusy ? "Publishing..." : "Publish to LinkedIn"}
            </button>
          </div>

          {linkedinProgress ? (
            <div
              id="linkedinPublishStatusBox"
              className="llm-progress-box"
              role="status"
              aria-live="polite"
            >
              <strong>{linkedinProgress}</strong>
            </div>
          ) : null}

          {linkedinError ? (
            <div
              id="linkedinPublishErrorBox"
              className="error-state"
              role="alert"
              style={{ marginTop: "0.5rem", textAlign: "left" }}
            >
              {linkedinError}
            </div>
          ) : null}

          {linkedinPosts.length > 0 ? (
            <div id="linkedinRecentPosts" style={{ marginTop: "0.65rem" }}>
              <div className="muted" style={{ fontWeight: 600, marginBottom: "0.3rem" }}>
                Recent LinkedIn publish activity
              </div>
              <ul className="ordered-members-list">
                {linkedinPosts.slice(0, 5).map((post) => (
                  <li key={post.id} className="ordered-member-row" data-social-post-id={post.id}>
                    <span>
                      <span
                        className={`pill ${
                          post.status === "published"
                            ? "pill-ok"
                            : post.status === "failed"
                              ? "pill-err"
                              : "pill-info"
                        }`}
                        style={{ marginRight: "0.4rem" }}
                      >
                        {post.status}
                      </span>
                      <span>{post.visibility}</span>
                      {post.error ? <span className="muted"> — {post.error}</span> : null}
                    </span>
                    {isSafeHttpUrl(post.external_url) ? (
                      <a
                        href={post.external_url}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="btn btn-sm"
                      >
                        View Post
                      </a>
                    ) : null}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </section>
      </div>
    </div>
  );
};
