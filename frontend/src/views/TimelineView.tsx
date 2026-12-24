import React, { useCallback, useEffect, useMemo, useState } from "react";
import { ApiError, apiClient } from "../api/client";
import type { Household, Interaction, Person } from "../types/api";

const INTERACTION_TYPES = [
  "call",
  "coffee",
  "letter",
  "dm",
  "meeting",
  "email",
  "note",
] as const;

interface TimelineViewProps {
  people: Person[];
  households: Household[];
  initialPersonId?: string | null;
  onInteractionLogged: () => Promise<void>;
  onNotify: (kind: "ok" | "err" | "warn" | "info", text: string) => void;
}

export const TimelineView: React.FC<TimelineViewProps> = ({
  people,
  households,
  initialPersonId,
  onInteractionLogged,
  onNotify,
}) => {
  const [interactions, setInteractions] = useState<Interaction[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [filterPersonId, setFilterPersonId] = useState(initialPersonId || "");
  const [filterType, setFilterType] = useState("");

  // Manual touchpoint logging form
  const [targetKind, setTargetKind] = useState<"person" | "household">("person");
  const [targetId, setTargetId] = useState(initialPersonId || "");
  const [interactionType, setInteractionType] = useState<string>("coffee");
  const [direction, setDirection] = useState("mutual");
  const [subject, setSubject] = useState("");
  const [summary, setSummary] = useState("");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (initialPersonId) {
      setFilterPersonId(initialPersonId);
      setTargetKind("person");
      setTargetId(initialPersonId);
    }
  }, [initialPersonId]);

  const loadInteractions = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const list = await apiClient.listInteractions({
        person_id: filterPersonId || undefined,
        interaction_type: filterType || undefined,
        limit: 200,
      });
      setInteractions(list);
    } catch (err) {
      setError(
        err instanceof ApiError ? err.friendlyMessage : "Failed to load interaction timeline.",
      );
    } finally {
      setLoading(false);
    }
  }, [filterPersonId, filterType]);

  useEffect(() => {
    void loadInteractions();
  }, [loadInteractions]);

  const handleLogTouchpoint = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!targetId) {
      onNotify("err", "Select a person or household for this touchpoint.");
      return;
    }
    setSaving(true);
    try {
      const created = await apiClient.createInteraction({
        interaction_type: interactionType,
        direction,
        subject: subject.trim(),
        summary: summary.trim(),
        person_id: targetKind === "person" ? targetId : null,
        household_id: targetKind === "household" ? targetId : null,
      });
      setInteractions((prev) => [created, ...prev]);
      setSubject("");
      setSummary("");
      await onInteractionLogged();
      onNotify("ok", `Logged ${created.interaction_type} interaction.`);
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to log interaction.",
      );
    } finally {
      setSaving(false);
    }
  };

  const targetPersonOptions = useMemo(() => {
    const base = people.slice(0, 300);
    if (targetKind === "person" && targetId && !base.some((p) => p.id === targetId)) {
      const selected = people.find((p) => p.id === targetId);
      if (selected) {
        return [selected, ...base];
      }
    }
    return base;
  }, [people, targetKind, targetId]);

  const filterPersonOptions = useMemo(() => {
    const base = people.slice(0, 300);
    if (filterPersonId && !base.some((p) => p.id === filterPersonId)) {
      const selected = people.find((p) => p.id === filterPersonId);
      if (selected) {
        return [selected, ...base];
      }
    }
    return base;
  }, [people, filterPersonId]);

  return (
    <section aria-label="Unified interaction timeline and manual logging">
      <div className="card" style={{ marginBottom: "0.9rem" }}>
        <div className="section-head">
          <div>
            <h2 className="section-title">Log Manual Touchpoint</h2>
            <p className="muted">
              Record a phone call, coffee, handwritten letter, or direct message. Updates each
              participant&apos;s last-contacted date automatically.
            </p>
          </div>
        </div>

        <form id="logInteractionForm" onSubmit={handleLogTouchpoint}>
          <div className="form-grid" style={{ marginBottom: "0.7rem" }}>
            <div className="field">
              <label htmlFor="interactionTargetKind">Participant type</label>
              <select
                id="interactionTargetKind"
                value={targetKind}
                onChange={(e) => {
                  setTargetKind(e.target.value as "person" | "household");
                  setTargetId("");
                }}
              >
                <option value="person">Person</option>
                <option value="household">Household (all members)</option>
              </select>
            </div>
            <div className="field">
              <label htmlFor="interactionTargetSelect">Participant</label>
              <select
                id="interactionTargetSelect"
                value={targetId}
                onChange={(e) => setTargetId(e.target.value)}
                required
              >
                <option value="">Select {targetKind}...</option>
                {targetKind === "person"
                  ? targetPersonOptions.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.name}
                      </option>
                    ))
                  : households.map((h) => (
                      <option key={h.id} value={h.id}>
                        {h.name}
                      </option>
                    ))}
              </select>
            </div>
            <div className="field">
              <label htmlFor="interactionTypeSelect">Touchpoint type</label>
              <select
                id="interactionTypeSelect"
                value={interactionType}
                onChange={(e) => setInteractionType(e.target.value)}
              >
                {INTERACTION_TYPES.map((t) => (
                  <option key={t} value={t}>
                    {t}
                  </option>
                ))}
              </select>
            </div>
            <div className="field">
              <label htmlFor="interactionDirectionSelect">Direction</label>
              <select
                id="interactionDirectionSelect"
                value={direction}
                onChange={(e) => setDirection(e.target.value)}
              >
                <option value="outbound">outbound</option>
                <option value="inbound">inbound</option>
                <option value="mutual">mutual</option>
              </select>
            </div>
          </div>

          <div className="form-grid" style={{ marginBottom: "0.75rem" }}>
            <div className="field">
              <label htmlFor="interactionSubjectInput">Subject / Title</label>
              <input
                id="interactionSubjectInput"
                value={subject}
                onChange={(e) => setSubject(e.target.value)}
                placeholder="Catch-up coffee downtown"
              />
            </div>
            <div className="field">
              <label htmlFor="interactionSummaryInput">Summary / Notes</label>
              <input
                id="interactionSummaryInput"
                value={summary}
                onChange={(e) => setSummary(e.target.value)}
                placeholder="Discussed spring conference plans and family updates"
              />
            </div>
          </div>

          <button
            type="submit"
            id="logInteractionSubmitBtn"
            className="btn btn-primary btn-sm"
            disabled={saving}
          >
            {saving ? "Logging..." : "Log Touchpoint"}
          </button>
        </form>
      </div>

      <div className="card">
        <div className="section-head">
          <h2 className="section-title">Interaction Timeline ({interactions.length})</h2>
          <div className="btn-row">
            <select
              id="timelinePersonFilter"
              aria-label="Filter timeline by contact"
              value={filterPersonId}
              onChange={(e) => setFilterPersonId(e.target.value)}
            >
              <option value="">All contacts</option>
              {filterPersonOptions.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
            </select>
            <select
              id="timelineTypeFilter"
              aria-label="Filter timeline by type"
              value={filterType}
              onChange={(e) => setFilterType(e.target.value)}
            >
              <option value="">All types</option>
              {INTERACTION_TYPES.map((t) => (
                <option key={t} value={t}>
                  {t}
                </option>
              ))}
            </select>
          </div>
        </div>

        {loading && interactions.length === 0 ? (
          <div className="loading-state" role="status">
            Loading interaction history...
          </div>
        ) : error ? (
          <div className="error-state" role="alert">
            <p>{error}</p>
            <button
              type="button"
              className="btn btn-sm"
              style={{ marginTop: "0.5rem" }}
              onClick={() => void loadInteractions()}
            >
              Retry
            </button>
          </div>
        ) : interactions.length === 0 ? (
          <div className="empty-state">
            No interactions recorded yet. Send a card or log a call, coffee, letter, or DM above.
          </div>
        ) : (
          <div className="timeline-list" id="interactionTimelineList">
            {interactions.map((inter) => (
              <article key={inter.id} className="timeline-item" data-interaction-id={inter.id}>
                <div className="timeline-item-head">
                  <div className="btn-row">
                    <span className="pill pill-info">{inter.interaction_type}</span>
                    <span className="pill pill-neutral">{inter.direction}</span>
                    <strong>{inter.subject || "(no subject)"}</strong>
                  </div>
                  <span className="muted">
                    {inter.occurred_at ? inter.occurred_at.slice(0, 16).replace("T", " ") : ""}
                  </span>
                </div>
                {inter.summary ? <p style={{ marginBottom: "0.35rem" }}>{inter.summary}</p> : null}
                <p className="muted">
                  Participants:{" "}
                  {inter.participants
                    .map((p) => p.person_name || p.person_id)
                    .join(", ") || "None"}
                </p>
              </article>
            ))}
          </div>
        )}
      </div>
    </section>
  );
};
