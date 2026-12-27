import React, { useEffect, useMemo, useState } from "react";
import { ApiError, apiClient } from "../api/client";
import type { DuplicateMatchReason, Household, Person } from "../types/api";

interface FieldSpec {
  key: keyof Person;
  label: string;
  multiline?: boolean;
  numeric?: boolean;
}

const MERGE_FIELD_SPECS: FieldSpec[] = [
  { key: "name", label: "Name" },
  { key: "salutation_name", label: "Dear... (salutation)" },
  { key: "circle", label: "Circle" },
  { key: "position", label: "Position" },
  { key: "affiliation", label: "Affiliation" },
  { key: "geography", label: "Geography" },
  { key: "household_id", label: "Household" },
  { key: "keep_in_touch_days", label: "Keep in touch (days)", numeric: true },
  { key: "connected_date", label: "Connected date" },
  { key: "latest_sample", label: "Latest sample" },
  { key: "history", label: "Relationship history", multiline: true },
  { key: "private_notes", label: "Private notes", multiline: true },
  { key: "private_notes_url", label: "Private notes URL" },
  { key: "followup_plan", label: "Follow-up plan", multiline: true },
  { key: "address_source", label: "Address source" },
  { key: "address_source_url", label: "Address source URL" },
  { key: "evidence", label: "Evidence" },
  { key: "evidence_url", label: "Evidence URL" },
];

function rawFieldStr(person: Person, key: keyof Person): string {
  const val = person[key];
  if (val === null || val === undefined) {
    return "";
  }
  return String(val).trim();
}

interface MergePeopleModalProps {
  personA: Person;
  personB: Person;
  households: Household[];
  matchReasons?: DuplicateMatchReason[];
  onClose: () => void;
  onMerged: (merged: Person, removedId: string) => Promise<void>;
  onIgnore?: (personAId: string, personBId: string) => Promise<void>;
  onNotify: (kind: "ok" | "err" | "warn" | "info", text: string) => void;
}

export const MergePeopleModal: React.FC<MergePeopleModalProps> = ({
  personA,
  personB,
  households,
  matchReasons = [],
  onClose,
  onMerged,
  onIgnore,
  onNotify,
}) => {
  const [keepId, setKeepId] = useState<string>(personA.id);
  const [finalValues, setFinalValues] = useState<Record<string, string>>({});
  const [showAutoMerged, setShowAutoMerged] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [ignoring, setIgnoring] = useState(false);

  const { conflicts, autoMerged } = useMemo(() => {
    const conflictList: FieldSpec[] = [];
    const autoList: Array<{ spec: FieldSpec; value: string }> = [];
    for (const spec of MERGE_FIELD_SPECS) {
      const va = rawFieldStr(personA, spec.key);
      const vb = rawFieldStr(personB, spec.key);
      if (va && vb && va !== vb) {
        conflictList.push(spec);
      } else {
        autoList.push({ spec, value: va || vb });
      }
    }
    return { conflicts: conflictList, autoMerged: autoList };
  }, [personA, personB]);

  useEffect(() => {
    const init: Record<string, string> = {};
    for (const spec of MERGE_FIELD_SPECS) {
      const va = rawFieldStr(personA, spec.key);
      const vb = rawFieldStr(personB, spec.key);
      if (va && vb && va !== vb) {
        init[spec.key] = keepId === personA.id ? va : vb;
      } else {
        init[spec.key] = va || vb;
      }
    }
    setFinalValues(init);
  }, [personA, personB, keepId]);

  const householdName = (hid: string): string => {
    if (!hid) {
      return "(none)";
    }
    return households.find((h) => h.id === hid)?.name || hid;
  };

  const mergedChannelLabels = useMemo(() => {
    const seen = new Set<string>();
    const items: string[] = [];
    for (const ch of [...personA.channels, ...personB.channels]) {
      const key = `${ch.channel_type}:${ch.value.trim().toLowerCase()}`;
      if (seen.has(key)) {
        continue;
      }
      seen.add(key);
      items.push(`${ch.channel_type}: ${ch.value}`);
    }
    return items;
  }, [personA.channels, personB.channels]);

  const handleConfirmMerge = async () => {
    const mergeId = keepId === personA.id ? personB.id : personA.id;
    const fields: Record<string, unknown> = {};
    for (const spec of MERGE_FIELD_SPECS) {
      const val = finalValues[spec.key] ?? "";
      if (spec.key === "name" && !val.trim()) {
        onNotify("err", "Merged contact name cannot be empty.");
        return;
      }
      if (spec.numeric) {
        fields[spec.key] = val.trim() ? Number(val.trim()) : null;
      } else if (spec.key === "household_id") {
        fields[spec.key] = val.trim() ? val.trim() : null;
      } else {
        fields[spec.key] = val;
      }
    }

    setSubmitting(true);
    try {
      const res = await apiClient.mergePeople(keepId, mergeId, fields);
      await onMerged(res.person, mergeId);
      onNotify(
        "ok",
        `Merged into "${res.person.name}" (${res.stats.channels_moved || 0} channels moved, ${res.stats.channels_deduped || 0} deduped).`,
      );
      onClose();
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to merge contacts.",
      );
    } finally {
      setSubmitting(false);
    }
  };

  const handleIgnore = async () => {
    if (!onIgnore) {
      return;
    }
    setIgnoring(true);
    try {
      await onIgnore(personA.id, personB.id);
      onClose();
    } finally {
      setIgnoring(false);
    }
  };

  return (
    <div
      className="dialog-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="mergePeopleTitle"
    >
      <div
        className="dialog-card"
        style={{ maxWidth: "820px", maxHeight: "90vh", overflowY: "auto" }}
      >
        <div className="section-head" style={{ marginBottom: "0.75rem" }}>
          <div>
            <h3 id="mergePeopleTitle" className="section-title">
              Merge Contacts
            </h3>
            <p className="muted">
              Identical and single-sided fields merge automatically. Choose or edit any field
              where the two contacts differ.
            </p>
          </div>
          <button type="button" className="btn btn-sm" onClick={onClose}>
            Close
          </button>
        </div>

        {matchReasons.length > 0 ? (
          <div style={{ display: "flex", gap: "0.35rem", flexWrap: "wrap", marginBottom: "0.85rem" }}>
            {matchReasons.map((r, idx) => (
              <span key={`${r.kind}-${idx}`} className="pill pill-info">
                {r.label}: {r.value}
              </span>
            ))}
          </div>
        ) : null}

        <div
          className="card-section"
          style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "0.75rem", marginBottom: "0.9rem" }}
        >
          {[personA, personB].map((p) => {
            const isKept = keepId === p.id;
            return (
              <label
                key={p.id}
                style={{
                  border: isKept ? "2px solid var(--accent, #233b50)" : "1px solid var(--rule)",
                  borderRadius: "var(--radius-sm, 6px)",
                  padding: "0.65rem",
                  cursor: "pointer",
                  display: "block",
                }}
              >
                <div style={{ display: "flex", alignItems: "center", gap: "0.45rem" }}>
                  <input
                    type="radio"
                    name="mergeKeepPerson"
                    checked={isKept}
                    onChange={() => setKeepId(p.id)}
                  />
                  <strong>{p.name}</strong>
                  {isKept ? <span className="pill pill-ok">Keep</span> : <span className="pill pill-neutral">Merge &amp; remove</span>}
                </div>
                <div className="muted" style={{ fontSize: "0.82rem", marginTop: "0.25rem" }}>
                  {[p.circle, p.position, p.affiliation].filter(Boolean).join(" | ") || "No role/circle"}
                </div>
                <div className="muted" style={{ fontSize: "0.78rem", marginTop: "0.15rem" }}>
                  ID: {p.id} ({p.channels.length} channels, {p.occasions.length} occasions)
                </div>
              </label>
            );
          })}
        </div>

        {conflicts.length === 0 ? (
          <div className="card-section" style={{ marginBottom: "0.9rem" }}>
            <span className="pill pill-ok">No conflicts</span> All profile fields match or are only
            filled on one contact.
          </div>
        ) : (
          <div className="card-section" style={{ marginBottom: "0.9rem" }}>
            <h4 style={{ margin: "0 0 0.65rem 0" }}>
              Fields that differ ({conflicts.length})
            </h4>
            {conflicts.map((spec) => {
              const va = rawFieldStr(personA, spec.key);
              const vb = rawFieldStr(personB, spec.key);
              const currentVal = finalValues[spec.key] ?? "";
              return (
                <div
                  key={spec.key}
                  style={{
                    borderTop: "1px solid var(--rule)",
                    paddingTop: "0.65rem",
                    marginTop: "0.65rem",
                  }}
                >
                  <div style={{ fontWeight: 600, marginBottom: "0.35rem" }}>{spec.label}</div>
                  <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "0.5rem", marginBottom: "0.4rem" }}>
                    <button
                      type="button"
                      className={`btn btn-sm ${currentVal === va ? "btn-primary" : ""}`}
                      style={{ textAlign: "left", whiteSpace: "normal" }}
                      onClick={() => setFinalValues((prev) => ({ ...prev, [spec.key]: va }))}
                    >
                      Use left: {spec.key === "household_id" ? householdName(va) : va}
                    </button>
                    <button
                      type="button"
                      className={`btn btn-sm ${currentVal === vb ? "btn-primary" : ""}`}
                      style={{ textAlign: "left", whiteSpace: "normal" }}
                      onClick={() => setFinalValues((prev) => ({ ...prev, [spec.key]: vb }))}
                    >
                      Use right: {spec.key === "household_id" ? householdName(vb) : vb}
                    </button>
                  </div>
                  {spec.multiline ? (
                    <>
                      <button
                        type="button"
                        className="btn btn-sm"
                        style={{ marginBottom: "0.35rem" }}
                        onClick={() =>
                          setFinalValues((prev) => ({ ...prev, [spec.key]: `${va}\n\n${vb}` }))
                        }
                      >
                        Combine both
                      </button>
                      <textarea
                        rows={3}
                        aria-label={`Final ${spec.label}`}
                        value={currentVal}
                        onChange={(e) =>
                          setFinalValues((prev) => ({ ...prev, [spec.key]: e.target.value }))
                        }
                        style={{ width: "100%" }}
                      />
                    </>
                  ) : spec.key === "household_id" ? (
                    <select
                      aria-label={`Final ${spec.label}`}
                      value={currentVal}
                      onChange={(e) =>
                        setFinalValues((prev) => ({ ...prev, [spec.key]: e.target.value }))
                      }
                      style={{ width: "100%" }}
                    >
                      <option value="">(None)</option>
                      {households.map((h) => (
                        <option key={h.id} value={h.id}>
                          {h.name}
                        </option>
                      ))}
                    </select>
                  ) : (
                    <input
                      type={spec.numeric ? "number" : "text"}
                      min={spec.numeric ? 1 : undefined}
                      aria-label={`Final ${spec.label}`}
                      value={currentVal}
                      onChange={(e) =>
                        setFinalValues((prev) => ({ ...prev, [spec.key]: e.target.value }))
                      }
                      style={{ width: "100%" }}
                    />
                  )}
                </div>
              );
            })}
          </div>
        )}

        <div className="card-section" style={{ marginBottom: "0.9rem" }}>
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => setShowAutoMerged((v) => !v)}
          >
            {showAutoMerged ? "Hide" : "Show"} auto-merged fields ({autoMerged.length})
          </button>
          {showAutoMerged ? (
            <div style={{ marginTop: "0.5rem", fontSize: "0.85rem" }}>
              {autoMerged
                .filter((item) => item.value)
                .map(({ spec, value }) => (
                  <div key={spec.key} style={{ marginBottom: "0.2rem" }}>
                    <strong>{spec.label}:</strong>{" "}
                    {spec.key === "household_id" ? householdName(value) : value}
                  </div>
                ))}
            </div>
          ) : null}
          <div style={{ marginTop: "0.6rem", fontSize: "0.85rem" }}>
            <strong>Combined channels ({mergedChannelLabels.length}, auto-deduplicated):</strong>{" "}
            {mergedChannelLabels.length > 0 ? mergedChannelLabels.join(" | ") : "none"}
          </div>
        </div>

        <div className="btn-row" style={{ justifyContent: "space-between" }}>
          <div>
            {onIgnore ? (
              <button
                type="button"
                className="btn btn-sm"
                disabled={ignoring || submitting}
                onClick={() => void handleIgnore()}
              >
                {ignoring ? "Ignoring..." : "Ignore This Pair"}
              </button>
            ) : null}
          </div>
          <div className="btn-row">
            <button type="button" className="btn btn-sm" onClick={onClose} disabled={submitting}>
              Cancel
            </button>
            <button
              type="button"
              id="confirmMergePeopleBtn"
              className="btn btn-primary btn-sm"
              disabled={submitting}
              onClick={() => void handleConfirmMerge()}
            >
              {submitting ? "Merging..." : "Merge into 1 Contact"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};
