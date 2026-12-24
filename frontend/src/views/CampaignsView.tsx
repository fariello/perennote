import React, { useCallback, useEffect, useState } from "react";
import { ApiError, apiClient } from "../api/client";
import type {
  Campaign,
  CampaignDecision,
  CampaignItem,
  Household,
  Person,
  TemplateSummary,
} from "../types/api";

const DECISIONS: CampaignDecision[] = [
  "Review",
  "Draft",
  "Scheduled",
  "Sent",
  "Hold",
  "Skip",
];

interface CampaignsViewProps {
  campaigns: Campaign[];
  people: Person[];
  households: Household[];
  templates: TemplateSummary[];
  loading: boolean;
  onCampaignsChanged: () => Promise<void>;
  onComposeForCampaignItem: (campaign: Campaign, item: CampaignItem) => void;
  onNotify: (kind: "ok" | "err" | "warn" | "info", text: string) => void;
}

export const CampaignsView: React.FC<CampaignsViewProps> = ({
  campaigns,
  people,
  households,
  templates,
  loading,
  onCampaignsChanged,
  onComposeForCampaignItem,
  onNotify,
}) => {
  const [selectedCampaignId, setSelectedCampaignId] = useState<string | null>(null);
  const [items, setItems] = useState<CampaignItem[]>([]);
  const [itemsLoading, setItemsLoading] = useState(false);
  const [decisionFilter, setDecisionFilter] = useState("");
  const [saving, setSaving] = useState(false);

  // Create campaign form
  const [showNewCampaign, setShowNewCampaign] = useState(false);
  const [newName, setNewName] = useState("");
  const [newOccasion, setNewOccasion] = useState("holiday");
  const [newTemplate, setNewTemplate] = useState("holiday-classic");
  const [newDescription, setNewDescription] = useState("");

  // Add item form
  const [targetKind, setTargetKind] = useState<"person" | "household">("person");
  const [targetId, setTargetId] = useState("");
  const [itemWave, setItemWave] = useState("A");
  const [itemNoteIdea, setItemNoteIdea] = useState("");

  const activeCampaign =
    campaigns.find((c) => c.id === selectedCampaignId) || campaigns[0] || null;

  const loadCampaignDetail = useCallback(async (cid: string) => {
    setItemsLoading(true);
    try {
      const res = await apiClient.getCampaign(cid);
      setItems(res.items);
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to load campaign items.",
      );
    } finally {
      setItemsLoading(false);
    }
  }, [onNotify]);

  useEffect(() => {
    if (activeCampaign) {
      if (activeCampaign.id !== selectedCampaignId) {
        setSelectedCampaignId(activeCampaign.id);
      }
      void loadCampaignDetail(activeCampaign.id);
    } else {
      setItems([]);
    }
  }, [activeCampaign?.id]);

  const peopleById = React.useMemo(() => {
    const map = new Map<string, Person>();
    for (const p of people) {
      map.set(p.id, p);
    }
    return map;
  }, [people]);

  const householdsById = React.useMemo(() => {
    const map = new Map<string, Household>();
    for (const h of households) {
      map.set(h.id, h);
    }
    return map;
  }, [households]);

  const handleCreateCampaign = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newName.trim()) {
      return;
    }
    setSaving(true);
    try {
      const created = await apiClient.createCampaign({
        name: newName.trim(),
        occasion_type: newOccasion,
        default_template: newTemplate,
        description: newDescription.trim(),
      });
      await onCampaignsChanged();
      setSelectedCampaignId(created.id);
      setNewName("");
      setNewDescription("");
      setShowNewCampaign(false);
      onNotify("ok", `Created campaign "${created.name}".`);
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to create campaign.",
      );
    } finally {
      setSaving(false);
    }
  };

  const handleAddItem = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!activeCampaign || !targetId) {
      onNotify("err", "Select a person or household to add to this campaign.");
      return;
    }
    setSaving(true);
    try {
      const created = await apiClient.createCampaignItem(activeCampaign.id, {
        person_id: targetKind === "person" ? targetId : null,
        household_id: targetKind === "household" ? targetId : null,
        wave: itemWave.trim(),
        decision: "Review",
        note_idea: itemNoteIdea.trim(),
      });
      setItems((prev) => [...prev, created]);
      setTargetId("");
      setItemNoteIdea("");
      await onCampaignsChanged();
      onNotify("ok", "Added recipient to campaign.");
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to add campaign item.",
      );
    } finally {
      setSaving(false);
    }
  };

  const handleUpdateItem = async (
    item: CampaignItem,
    patch: Partial<{ decision: CampaignDecision; wave: string; approved_detail: string }>,
  ) => {
    try {
      const updated = await apiClient.updateCampaignItem(item.id, patch);
      setItems((prev) => prev.map((it) => (it.id === updated.id ? updated : it)));
      await onCampaignsChanged();
      onNotify("ok", "Updated campaign item.");
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to update campaign item.",
      );
    }
  };

  const handleDeleteItem = async (itemId: string) => {
    try {
      await apiClient.deleteCampaignItem(itemId);
      setItems((prev) => prev.filter((it) => it.id !== itemId));
      await onCampaignsChanged();
      onNotify("ok", "Removed item from campaign.");
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to remove campaign item.",
      );
    }
  };

  const targetPersonOptions = React.useMemo(() => {
    const base = people.slice(0, 300);
    if (targetKind === "person" && targetId && !base.some((p) => p.id === targetId)) {
      const selected = people.find((p) => p.id === targetId);
      if (selected) {
        return [selected, ...base];
      }
    }
    return base;
  }, [people, targetKind, targetId]);

  const filteredItems = items.filter(
    (it) => !decisionFilter || it.decision === decisionFilter,
  );

  return (
    <section className="split-layout" aria-label="Occasion campaigns and triage">
      <aside className="card">
        <div className="section-head">
          <h2 className="section-title">Campaigns ({campaigns.length})</h2>
          <button
            type="button"
            id="newCampaignToggleBtn"
            className="btn btn-primary btn-sm"
            onClick={() => setShowNewCampaign((v) => !v)}
          >
            {showNewCampaign ? "Cancel" : "+ New"}
          </button>
        </div>

        {showNewCampaign ? (
          <form
            id="createCampaignForm"
            onSubmit={handleCreateCampaign}
            className="card-section"
            style={{ marginBottom: "0.75rem" }}
          >
            <div className="field" style={{ marginBottom: "0.5rem" }}>
              <label htmlFor="newCampaignName">Campaign name</label>
              <input
                id="newCampaignName"
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                placeholder="2026 Holidays"
                required
              />
            </div>
            <div className="field" style={{ marginBottom: "0.5rem" }}>
              <label htmlFor="newCampaignOccasion">Occasion</label>
              <select
                id="newCampaignOccasion"
                value={newOccasion}
                onChange={(e) => setNewOccasion(e.target.value)}
              >
                <option value="holiday">Holiday</option>
                <option value="birthday">Birthday</option>
                <option value="thanks">Thanks</option>
                <option value="personal">Personal</option>
              </select>
            </div>
            <div className="field" style={{ marginBottom: "0.5rem" }}>
              <label htmlFor="newCampaignTemplate">Default template</label>
              <select
                id="newCampaignTemplate"
                value={newTemplate}
                onChange={(e) => setNewTemplate(e.target.value)}
              >
                {templates.length > 0 ? (
                  templates.map((t) => (
                    <option key={t.id} value={t.id}>
                      {t.name}
                    </option>
                  ))
                ) : (
                  <option value="holiday-classic">Holiday Classic</option>
                )}
              </select>
            </div>
            <div className="field" style={{ marginBottom: "0.6rem" }}>
              <label htmlFor="newCampaignDescription">Description</label>
              <input
                id="newCampaignDescription"
                value={newDescription}
                onChange={(e) => setNewDescription(e.target.value)}
              />
            </div>
            <button
              type="submit"
              id="createCampaignSubmitBtn"
              className="btn btn-primary btn-sm"
              disabled={saving}
            >
              Create Campaign
            </button>
          </form>
        ) : null}

        {loading && campaigns.length === 0 ? (
          <div className="loading-state" role="status">
            Loading campaigns...
          </div>
        ) : campaigns.length === 0 ? (
          <div className="empty-state">
            No campaigns yet. Create one for seasonal or recurring outreach, or compose standalone
            ad-hoc cards directly from the Composer.
          </div>
        ) : (
          <div className="timeline-list">
            {campaigns.map((camp) => {
              const counts = camp.decision_counts || {};
              const total = Object.values(counts).reduce((acc, v) => acc + v, 0);
              return (
                <button
                  key={camp.id}
                  type="button"
                  className={`person-row ${activeCampaign?.id === camp.id ? "selected" : ""}`}
                  style={{ border: "1px solid var(--rule)", borderRadius: "var(--radius-sm)" }}
                  onClick={() => setSelectedCampaignId(camp.id)}
                >
                  <span className="person-row-name">{camp.name}</span>
                  <span className="person-row-meta">
                    {camp.occasion_type} · {total} items · {counts.Sent || 0} sent
                  </span>
                </button>
              );
            })}
          </div>
        )}
      </aside>

      <div className="card">
        {!activeCampaign ? (
          <div className="empty-state">Select or create a campaign to manage its recipients.</div>
        ) : (
          <>
            <div className="section-head">
              <div>
                <h2 className="section-title">{activeCampaign.name}</h2>
                <p className="muted">
                  Occasion: {activeCampaign.occasion_type} · Template:{" "}
                  {activeCampaign.default_template}
                </p>
              </div>
              <div className="field" style={{ minWidth: 160 }}>
                <label htmlFor="campaignDecisionFilter">Decision filter</label>
                <select
                  id="campaignDecisionFilter"
                  value={decisionFilter}
                  onChange={(e) => setDecisionFilter(e.target.value)}
                >
                  <option value="">All decisions</option>
                  {DECISIONS.map((d) => (
                    <option key={d} value={d}>
                      {d}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            <form
              id="addCampaignItemForm"
              onSubmit={handleAddItem}
              className="form-grid card-section"
              style={{ marginBottom: "0.85rem", paddingTop: 0, borderTop: "none" }}
            >
              <div className="field">
                <label htmlFor="campItemTargetKind">Target type</label>
                <select
                  id="campItemTargetKind"
                  value={targetKind}
                  onChange={(e) => {
                    setTargetKind(e.target.value as "person" | "household");
                    setTargetId("");
                  }}
                >
                  <option value="person">Person</option>
                  <option value="household">Household</option>
                </select>
              </div>
              <div className="field">
                <label htmlFor="campItemTargetSelect">Recipient</label>
                <select
                  id="campItemTargetSelect"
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
                <label htmlFor="campItemWave">Wave</label>
                <input
                  id="campItemWave"
                  value={itemWave}
                  onChange={(e) => setItemWave(e.target.value)}
                  placeholder="A, B..."
                />
              </div>
              <div className="field">
                <label htmlFor="campItemIdea">Note idea</label>
                <input
                  id="campItemIdea"
                  value={itemNoteIdea}
                  onChange={(e) => setItemNoteIdea(e.target.value)}
                  placeholder="Mention autumn project"
                />
              </div>
              <div className="field" style={{ justifyContent: "flex-end" }}>
                <button
                  type="submit"
                  id="addCampaignItemBtn"
                  className="btn btn-primary btn-sm"
                  disabled={saving}
                >
                  Add to Campaign
                </button>
              </div>
            </form>

            {itemsLoading ? (
              <div className="loading-state" role="status">
                Loading campaign items...
              </div>
            ) : filteredItems.length === 0 ? (
              <div className="empty-state">No campaign recipients match the current filter.</div>
            ) : (
              <table className="data-table" id="campaignItemsTable">
                <thead>
                  <tr>
                    <th>Recipient</th>
                    <th>Wave</th>
                    <th>Decision</th>
                    <th>Note Idea</th>
                    <th>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredItems.map((it) => {
                    const label = it.person_id
                      ? peopleById.get(it.person_id)?.name || it.person_id
                      : it.household_id
                        ? `Household: ${householdsById.get(it.household_id)?.name || it.household_id}`
                        : "Unknown";
                    return (
                      <tr key={it.id} data-campaign-item-id={it.id}>
                        <td>
                          <strong>{label}</strong>
                          {it.sent_on ? <div className="muted">Sent {it.sent_on}</div> : null}
                        </td>
                        <td>{it.wave || "-"}</td>
                        <td>
                          <select
                            aria-label={`Decision for ${label}`}
                            value={it.decision}
                            onChange={(e) =>
                              void handleUpdateItem(it, {
                                decision: e.target.value as CampaignDecision,
                              })
                            }
                          >
                            {DECISIONS.map((d) => (
                              <option key={d} value={d}>
                                {d}
                              </option>
                            ))}
                          </select>
                        </td>
                        <td>{it.note_idea || it.approved_detail || "-"}</td>
                        <td className="btn-row">
                          <button
                            type="button"
                            className="btn btn-primary btn-sm"
                            onClick={() => onComposeForCampaignItem(activeCampaign, it)}
                          >
                            Compose Card
                          </button>
                          <button
                            type="button"
                            className="btn btn-danger btn-sm"
                            onClick={() => void handleDeleteItem(it.id)}
                          >
                            Remove
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )}
          </>
        )}
      </div>
    </section>
  );
};
