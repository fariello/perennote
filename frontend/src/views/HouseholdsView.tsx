import React, { useState } from "react";
import { ApiError, apiClient } from "../api/client";
import type { Household, Person } from "../types/api";

interface HouseholdsViewProps {
  households: Household[];
  people: Person[];
  loading: boolean;
  onHouseholdsChanged: () => Promise<void>;
  onComposeForHousehold: (household: Household) => void;
  onNotify: (kind: "ok" | "err" | "warn" | "info", text: string) => void;
}

export const HouseholdsView: React.FC<HouseholdsViewProps> = ({
  households,
  people,
  loading,
  onHouseholdsChanged,
  onComposeForHousehold,
  onNotify,
}) => {
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [salutation, setSalutation] = useState("");
  const [postalAddress, setPostalAddress] = useState("");
  const [notes, setNotes] = useState("");
  const [memberIds, setMemberIds] = useState<string[]>([]);
  const [memberFilter, setMemberFilter] = useState("");
  const [saving, setSaving] = useState(false);

  const resetForm = () => {
    setSelectedId(null);
    setName("");
    setSalutation("");
    setPostalAddress("");
    setNotes("");
    setMemberIds([]);
  };

  const selectHousehold = (hh: Household) => {
    setSelectedId(hh.id);
    setName(hh.name);
    setSalutation(hh.salutation_name);
    setPostalAddress(hh.postal_address);
    setNotes(hh.notes);
    setMemberIds([...hh.member_ids]);
  };

  const toggleMember = (pid: string) => {
    setMemberIds((prev) =>
      prev.includes(pid) ? prev.filter((id) => id !== pid) : [...prev, pid],
    );
  };

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim()) {
      onNotify("err", "Household name is required.");
      return;
    }
    setSaving(true);
    try {
      if (selectedId) {
        await apiClient.updateHousehold(selectedId, {
          name: name.trim(),
          salutation_name: salutation.trim(),
          postal_address: postalAddress,
          notes,
          member_ids: memberIds,
        });
        onNotify("ok", `Updated household "${name.trim()}".`);
      } else {
        const created = await apiClient.createHousehold({
          name: name.trim(),
          salutation_name: salutation.trim(),
          postal_address: postalAddress,
          notes,
          member_ids: memberIds,
        });
        setSelectedId(created.id);
        onNotify("ok", `Created household "${created.name}".`);
      }
      await onHouseholdsChanged();
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to save household.",
      );
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (hh: Household) => {
    setSaving(true);
    try {
      await apiClient.deleteHousehold(hh.id);
      if (selectedId === hh.id) {
        resetForm();
      }
      await onHouseholdsChanged();
      onNotify("ok", `Deleted household "${hh.name}".`);
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to delete household.",
      );
    } finally {
      setSaving(false);
    }
  };

  const filteredPeople = memberFilter.trim()
    ? people.filter((p) => p.name.toLowerCase().includes(memberFilter.trim().toLowerCase()))
    : (() => {
        const base = people.slice(0, 60);
        const baseIds = new Set(base.map((p) => p.id));
        const extraSelected = people.filter(
          (p) => memberIds.includes(p.id) && !baseIds.has(p.id),
        );
        return extraSelected.length > 0 ? [...extraSelected, ...base] : base;
      })();

  return (
    <section className="split-layout" aria-label="Households management">
      <aside className="card">
        <div className="section-head">
          <h2 className="section-title">Households ({households.length})</h2>
          <button type="button" className="btn btn-primary btn-sm" onClick={resetForm}>
            + New
          </button>
        </div>

        {loading && households.length === 0 ? (
          <div className="loading-state" role="status">
            Loading households...
          </div>
        ) : households.length === 0 ? (
          <div className="empty-state">
            No households created yet. Group family members or couples to send joint cards.
          </div>
        ) : (
          <div className="timeline-list">
            {households.map((hh) => (
              <div
                key={hh.id}
                className="timeline-item"
                style={{
                  borderColor: selectedId === hh.id ? "var(--accent)" : undefined,
                  background: selectedId === hh.id ? "var(--accent-tint)" : undefined,
                }}
              >
                <div className="timeline-item-head">
                  <strong>{hh.name}</strong>
                  <span className="pill pill-neutral">{hh.members.length} members</span>
                </div>
                <p className="muted" style={{ marginBottom: "0.45rem" }}>
                  {hh.members.map((m) => m.name).join(", ") || "No members assigned"}
                </p>
                <div className="btn-row">
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={() => selectHousehold(hh)}
                  >
                    Edit
                  </button>
                  <button
                    type="button"
                    className="btn btn-primary btn-sm"
                    onClick={() => onComposeForHousehold(hh)}
                  >
                    Compose Card
                  </button>
                  <button
                    type="button"
                    className="btn btn-danger btn-sm"
                    disabled={saving}
                    onClick={() => void handleDelete(hh)}
                  >
                    Delete
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </aside>

      <div className="card">
        <div className="section-head">
          <h2 className="section-title">
            {selectedId ? "Edit Household" : "Create Household"}
          </h2>
        </div>

        <form onSubmit={handleSave} id="householdForm">
          <div className="form-grid" style={{ marginBottom: "0.8rem" }}>
            <div className="field">
              <label htmlFor="householdNameInput">Household name</label>
              <input
                id="householdNameInput"
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="The Alvarez Family"
                required
              />
            </div>
            <div className="field">
              <label htmlFor="householdSalutationInput">Salutation name</label>
              <input
                id="householdSalutationInput"
                value={salutation}
                onChange={(e) => setSalutation(e.target.value)}
                placeholder="Maya & Sam"
              />
            </div>
          </div>

          <div className="form-grid" style={{ marginBottom: "0.8rem" }}>
            <div className="field">
              <label htmlFor="householdPostalInput">Postal address</label>
              <textarea
                id="householdPostalInput"
                value={postalAddress}
                onChange={(e) => setPostalAddress(e.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="householdNotesInput">Notes</label>
              <textarea
                id="householdNotesInput"
                value={notes}
                onChange={(e) => setNotes(e.target.value)}
              />
            </div>
          </div>

          <div className="card-section">
            <div className="section-head">
              <h3 className="section-title" style={{ fontSize: "0.92rem" }}>
                Members ({memberIds.length} selected)
              </h3>
              <input
                type="search"
                className="search-input"
                style={{ maxWidth: 240 }}
                value={memberFilter}
                onChange={(e) => setMemberFilter(e.target.value)}
                placeholder="Filter contacts..."
                aria-label="Filter contacts for household membership"
              />
            </div>
            <div
              style={{
                maxHeight: 220,
                overflowY: "auto",
                border: "1px solid var(--rule)",
                borderRadius: "var(--radius-sm)",
                padding: "0.5rem 0.7rem",
                display: "grid",
                gridTemplateColumns: "repeat(auto-fill, minmax(210px, 1fr))",
                gap: "0.4rem",
              }}
            >
              {filteredPeople.map((p) => (
                <label key={p.id} className="field-inline">
                  <input
                    type="checkbox"
                    checked={memberIds.includes(p.id)}
                    onChange={() => toggleMember(p.id)}
                  />
                  <span>{p.name}</span>
                </label>
              ))}
            </div>
          </div>

          <div className="btn-row" style={{ marginTop: "0.9rem" }}>
            <button
              type="submit"
              id="saveHouseholdBtn"
              className="btn btn-primary"
              disabled={saving}
            >
              {saving ? "Saving..." : selectedId ? "Save Household" : "Create Household"}
            </button>
            {selectedId ? (
              <button type="button" className="btn" onClick={resetForm}>
                Cancel Edit
              </button>
            ) : null}
          </div>
        </form>
      </div>
    </section>
  );
};
