import React from "react";

export interface BannerMessage {
  kind: "ok" | "err" | "warn" | "info";
  text: string;
}

interface StatusBannerProps {
  banner: BannerMessage | null;
  onDismiss: () => void;
}

export const StatusBanner: React.FC<StatusBannerProps> = ({ banner, onDismiss }) => {
  if (!banner) {
    return (
      <div
        aria-live="polite"
        aria-atomic="true"
        style={{ position: "absolute", width: 1, height: 1, overflow: "hidden" }}
      />
    );
  }

  const isError = banner.kind === "err";
  return (
    <div
      id="statusBanner"
      className={`status-banner ${banner.kind}`}
      role={isError ? "alert" : "status"}
      aria-live={isError ? "assertive" : "polite"}
      aria-atomic="true"
    >
      <span>{banner.text}</span>
      <button
        type="button"
        className="btn btn-sm"
        onClick={onDismiss}
        aria-label="Dismiss notification"
      >
        Dismiss
      </button>
    </div>
  );
};
