import React, { useEffect, useRef, useState } from "react";
import { ApiError, apiClient } from "../api/client";
import type { MediaAsset, MediaAssetKind } from "../types/api";

interface MediaUploadPanelProps {
  defaultKind?: MediaAssetKind;
  onUploaded: (asset: MediaAsset) => void;
  onNotify: (kind: "ok" | "err" | "warn" | "info", text: string) => void;
}

interface CropState {
  x: number;
  y: number;
  w: number;
  h: number;
}

export const MediaUploadPanel: React.FC<MediaUploadPanelProps> = ({
  defaultKind = "photo",
  onUploaded,
  onNotify,
}) => {
  const [assetKind, setAssetKind] = useState<MediaAssetKind>(defaultKind);
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  const [naturalSize, setNaturalSize] = useState<{ w: number; h: number } | null>(null);
  const [cropEnabled, setCropEnabled] = useState(false);
  const [crop, setCrop] = useState<CropState>({ x: 0, y: 0, w: 0, h: 0 });
  const [altText, setAltText] = useState("");
  const [caption, setCaption] = useState("");
  const [uploading, setUploading] = useState(false);
  const [inlineError, setInlineError] = useState<string | null>(null);
  const [inlineSuccess, setInlineSuccess] = useState<string | null>(null);

  const fileInputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    return () => {
      if (previewUrl) {
        URL.revokeObjectURL(previewUrl);
      }
    };
  }, [previewUrl]);

  const resetFileSelection = () => {
    if (previewUrl) {
      URL.revokeObjectURL(previewUrl);
    }
    setSelectedFile(null);
    setPreviewUrl(null);
    setNaturalSize(null);
    setCropEnabled(false);
    setCrop({ x: 0, y: 0, w: 0, h: 0 });
    if (fileInputRef.current) {
      fileInputRef.current.value = "";
    }
  };

  const handleFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    setInlineError(null);
    setInlineSuccess(null);
    const file = e.target.files?.[0] || null;
    if (previewUrl) {
      URL.revokeObjectURL(previewUrl);
    }
    setSelectedFile(file);
    setNaturalSize(null);
    setCropEnabled(false);
    setCrop({ x: 0, y: 0, w: 0, h: 0 });

    if (!file) {
      setPreviewUrl(null);
      return;
    }

    const objUrl = URL.createObjectURL(file);
    setPreviewUrl(objUrl);

    const probe = new window.Image();
    probe.onload = () => {
      const w = probe.naturalWidth;
      const h = probe.naturalHeight;
      if (w > 0 && h > 0) {
        setNaturalSize({ w, h });
        setCrop({ x: 0, y: 0, w, h });
      }
    };
    probe.onerror = () => {
      setNaturalSize(null);
    };
    probe.src = objUrl;
  };

  const applyAspectPreset = (ratioW: number, ratioH: number) => {
    if (!naturalSize) {
      return;
    }
    const targetRatio = ratioW / ratioH;
    const currentRatio = naturalSize.w / naturalSize.h;
    let cw = naturalSize.w;
    let ch = naturalSize.h;
    if (currentRatio > targetRatio) {
      cw = Math.max(1, Math.round(naturalSize.h * targetRatio));
    } else {
      ch = Math.max(1, Math.round(naturalSize.w / targetRatio));
    }
    const cx = Math.floor((naturalSize.w - cw) / 2);
    const cy = Math.floor((naturalSize.h - ch) / 2);
    setCropEnabled(true);
    setCrop({ x: cx, y: cy, w: cw, h: ch });
  };

  const handleUpload = async (useCrop: boolean) => {
    if (!selectedFile) {
      setInlineError("Choose a JPEG, PNG, or WebP file before uploading.");
      return;
    }
    setInlineError(null);
    setInlineSuccess(null);

    let cropPayload: { x: number; y: number; w: number; h: number } | null = null;
    if (useCrop && naturalSize) {
      if (
        crop.x < 0 ||
        crop.y < 0 ||
        crop.w <= 0 ||
        crop.h <= 0 ||
        crop.x + crop.w > naturalSize.w ||
        crop.y + crop.h > naturalSize.h
      ) {
        setInlineError(
          `Crop rectangle must stay inside image bounds (${naturalSize.w} x ${naturalSize.h} px).`,
        );
        return;
      }
      cropPayload = { x: crop.x, y: crop.y, w: crop.w, h: crop.h };
    }

    setUploading(true);
    try {
      const created = await apiClient.uploadMediaAsset(selectedFile, {
        asset_kind: assetKind,
        alt_text: altText.trim(),
        caption: caption.trim(),
        crop: cropPayload,
      });
      onUploaded(created);
      const kb = (created.byte_size / 1024).toFixed(1);
      const msg = `Uploaded sanitized ${created.asset_kind} (${created.width || "?"}x${created.height || "?"} px, ${kb} KB).`;
      setInlineSuccess(msg);
      onNotify("ok", msg);
      setAltText("");
      setCaption("");
      resetFileSelection();
    } catch (err) {
      const msg =
        err instanceof ApiError
          ? err.friendlyMessage
          : "Upload failed. Ensure the file is a valid JPEG, PNG, or WebP image.";
      setInlineError(msg);
      onNotify("err", msg);
    } finally {
      setUploading(false);
    }
  };

  return (
    <div className="card" id="mediaUploadPanel">
      <div className="section-head">
        <div>
          <h3 className="section-title">Upload Photo or Handwritten Signature</h3>
          <p className="muted">
            Accepts raster JPEG, PNG, or WebP files (up to 20 MB and 25 megapixels).
          </p>
        </div>
      </div>

      <div id="rawDiscardNotice" className="private-box" role="note" style={{ marginBottom: "0.85rem" }}>
        <strong>Privacy &amp; storage notice:</strong> Raw camera originals are discarded
        immediately after server-side sanitization (all EXIF and GPS metadata are stripped; photos
        are resized to &le;1120 px and compressed to &le;180 KB JPEG; signatures preserve PNG
        transparency) and cannot be recovered from Perennote after upload.
      </div>

      {inlineError ? (
        <div id="mediaUploadError" className="error-state" role="alert" style={{ marginBottom: "0.75rem", textAlign: "left" }}>
          {inlineError}
        </div>
      ) : null}

      {inlineSuccess ? (
        <div id="mediaUploadSuccess" className="status-banner ok" role="status" aria-live="polite" style={{ margin: "0 0 0.75rem 0" }}>
          <span>{inlineSuccess}</span>
        </div>
      ) : null}

      {uploading ? (
        <div id="mediaUploadProgress" role="status" aria-live="polite" style={{ marginBottom: "0.75rem" }}>
          <p className="muted" style={{ marginBottom: "0.25rem" }}>
            Uploading and sanitizing image on server...
          </p>
          <progress aria-label="Uploading media" style={{ width: "100%" }} />
        </div>
      ) : null}

      <div className="form-grid" style={{ marginBottom: "0.75rem" }}>
        <div className="field">
          <label htmlFor="mediaKindSelect">Asset type</label>
          <select
            id="mediaKindSelect"
            value={assetKind}
            disabled={uploading}
            onChange={(e) => setAssetKind(e.target.value as MediaAssetKind)}
          >
            <option value="photo">Card Photo (sanitized JPEG &le; 180 KB)</option>
            <option value="signature">Handwritten Signature (transparent PNG)</option>
          </select>
        </div>
        <div className="field">
          <label htmlFor="mediaFileInput">Image file (JPEG, PNG, or WebP)</label>
          <input
            ref={fileInputRef}
            id="mediaFileInput"
            type="file"
            accept="image/jpeg,image/png,image/webp,.jpg,.jpeg,.png,.webp"
            disabled={uploading}
            onChange={handleFileChange}
          />
        </div>
        <div className="field">
          <label htmlFor="mediaAltInput">Alt text (accessibility description)</label>
          <input
            id="mediaAltInput"
            value={altText}
            disabled={uploading}
            onChange={(e) => setAltText(e.target.value)}
            placeholder="Autumn foliage along the river"
          />
        </div>
        <div className="field">
          <label htmlFor="mediaCaptionInput">Default caption (optional)</label>
          <input
            id="mediaCaptionInput"
            value={caption}
            disabled={uploading}
            onChange={(e) => setCaption(e.target.value)}
            placeholder="October hike near the ridge"
          />
        </div>
      </div>

      {selectedFile ? (
        <div className="crop-workbench" style={{ marginBottom: "0.85rem" }}>
          <div className="section-head" style={{ marginBottom: "0.5rem" }}>
            <span className="muted">
              Selected: <strong>{selectedFile.name}</strong> (
              {(selectedFile.size / 1024).toFixed(1)} KB
              {naturalSize ? `, ${naturalSize.w} x ${naturalSize.h} px` : ""})
            </span>
            {naturalSize ? (
              <label className="field-inline">
                <input
                  id="mediaEnableCropCheckbox"
                  type="checkbox"
                  checked={cropEnabled}
                  disabled={uploading}
                  onChange={(e) => setCropEnabled(e.target.checked)}
                />
                Crop before upload (server still validates full pipeline)
              </label>
            ) : null}
          </div>

          {previewUrl && naturalSize ? (
            <div className="crop-preview-row">
              <div className="crop-preview-box">
                <img
                  src={previewUrl}
                  alt="Selected upload preview"
                  className="crop-preview-img"
                />
                {cropEnabled && naturalSize.w > 0 && naturalSize.h > 0 ? (
                  <div
                    className="crop-overlay-rect"
                    aria-hidden="true"
                    style={{
                      left: `${(crop.x / naturalSize.w) * 100}%`,
                      top: `${(crop.y / naturalSize.h) * 100}%`,
                      width: `${(crop.w / naturalSize.w) * 100}%`,
                      height: `${(crop.h / naturalSize.h) * 100}%`,
                    }}
                  />
                ) : null}
              </div>

              {cropEnabled ? (
                <div className="crop-controls">
                  <div className="btn-row" style={{ marginBottom: "0.5rem" }}>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() =>
                        setCrop({ x: 0, y: 0, w: naturalSize.w, h: naturalSize.h })
                      }
                    >
                      Full
                    </button>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => applyAspectPreset(16, 9)}
                    >
                      16:9 Banner
                    </button>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => applyAspectPreset(4, 3)}
                    >
                      4:3 Inset
                    </button>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => applyAspectPreset(1, 1)}
                    >
                      1:1 Square
                    </button>
                  </div>
                  <div className="form-grid">
                    <div className="field">
                      <label htmlFor="cropXInput">Crop X (px)</label>
                      <input
                        id="cropXInput"
                        type="number"
                        min={0}
                        max={Math.max(0, naturalSize.w - 1)}
                        value={crop.x}
                        onChange={(e) =>
                          setCrop((prev) => ({ ...prev, x: Number(e.target.value) || 0 }))
                        }
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="cropYInput">Crop Y (px)</label>
                      <input
                        id="cropYInput"
                        type="number"
                        min={0}
                        max={Math.max(0, naturalSize.h - 1)}
                        value={crop.y}
                        onChange={(e) =>
                          setCrop((prev) => ({ ...prev, y: Number(e.target.value) || 0 }))
                        }
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="cropWInput">Crop Width (px)</label>
                      <input
                        id="cropWInput"
                        type="number"
                        min={1}
                        max={naturalSize.w}
                        value={crop.w}
                        onChange={(e) =>
                          setCrop((prev) => ({ ...prev, w: Number(e.target.value) || 1 }))
                        }
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="cropHInput">Crop Height (px)</label>
                      <input
                        id="cropHInput"
                        type="number"
                        min={1}
                        max={naturalSize.h}
                        value={crop.h}
                        onChange={(e) =>
                          setCrop((prev) => ({ ...prev, h: Number(e.target.value) || 1 }))
                        }
                      />
                    </div>
                  </div>
                </div>
              ) : null}
            </div>
          ) : null}
        </div>
      ) : null}

      <div className="btn-row">
        <button
          type="button"
          id="uploadUncroppedBtn"
          className="btn btn-primary"
          disabled={uploading || !selectedFile}
          onClick={() => void handleUpload(false)}
        >
          {uploading ? "Uploading..." : "Upload Uncropped"}
        </button>
        {cropEnabled && naturalSize ? (
          <button
            type="button"
            id="uploadCroppedBtn"
            className="btn"
            disabled={uploading || !selectedFile}
            onClick={() => void handleUpload(true)}
          >
            Upload Cropped Region
          </button>
        ) : null}
        {selectedFile ? (
          <button
            type="button"
            className="btn"
            disabled={uploading}
            onClick={resetFileSelection}
          >
            Clear Selection
          </button>
        ) : null}
      </div>
    </div>
  );
};
