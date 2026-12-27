import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError, apiClient } from "../api/client";
import type {
  DuplicateMatchReason,
  DuplicateSuggestion,
  Household,
  OccasionDate,
  OccasionType,
  Person,
  PersonChannel,
  RecurrenceType,
} from "../types/api";
import { buildPeopleSearchIndex, filterAndRankPeople } from "../utils/searchIndex";
import { VirtualList } from "../components/VirtualList";
import { MergePeopleModal } from "../components/MergePeopleModal";

const CHANNEL_TYPES = [
  "email",
  "work_email",
  "phone",
  "linkedin",
  "postal",
  "website",
  "social",
  "other",
] as const;

const OCCASION_TYPES: OccasionType[] = [
  "birthday",
  "anniversary",
  "work_anniversary",
  "follow_up",
  "custom",
];

interface PeopleViewProps {
  people: Person[];
  households: Household[];
  loading: boolean;
  error: string | null;
  selectedPersonId: string | null;
  onSelectPerson: (id: string | null) => void;
  onPeopleChanged: () => Promise<void>;
  onPersonUpdatedLocal: (updated: Person) => void;
  onPersonCreatedLocal: (created: Person) => void;
  onPersonDeletedLocal: (deletedId: string) => void;
  onComposeForPerson: (person: Person) => void;
  onLogTouchpointForPerson: (person: Person) => void;
  onNotify: (kind: "ok" | "err" | "warn" | "info", text: string) => void;
}

interface PersonFormState {
  name: string;
  salutation_name: string;
  circle: string;
  household_id: string;
  position: string;
  affiliation: string;
  geography: string;
  keep_in_touch_days: string;
  connected_date: string;
  latest_sample: string;
  history: string;
  private_notes: string;
  private_notes_url: string;
  followup_plan: string;
  address_source: string;
  address_source_url: string;
  evidence: string;
  evidence_url: string;
}

function formFromPerson(p: Person): PersonFormState {
  return {
    name: p.name,
    salutation_name: p.salutation_name,
    circle: p.circle,
    household_id: p.household_id || "",
    position: p.position,
    affiliation: p.affiliation,
    geography: p.geography,
    keep_in_touch_days:
      p.keep_in_touch_days !== null && p.keep_in_touch_days !== undefined
        ? String(p.keep_in_touch_days)
        : "",
    connected_date: p.connected_date,
    latest_sample: p.latest_sample,
    history: p.history,
    private_notes: p.private_notes,
    private_notes_url: p.private_notes_url,
    followup_plan: p.followup_plan,
    address_source: p.address_source,
    address_source_url: p.address_source_url,
    evidence: p.evidence,
    evidence_url: p.evidence_url,
  };
}

export const PeopleView: React.FC<PeopleViewProps> = ({
  people,
  households,
  loading,
  error,
  selectedPersonId,
  onSelectPerson,
  onPeopleChanged,
  onPersonUpdatedLocal,
  onPersonCreatedLocal,
  onPersonDeletedLocal,
  onComposeForPerson,
  onLogTouchpointForPerson,
  onNotify,
}) => {
  const [searchQuery, setSearchQuery] = useState("");
  const [circleFilter, setCircleFilter] = useState("");
  const [saving, setSaving] = useState(false);
  const [importing, setImporting] = useState(false);
  const [overwriteImport, setOverwriteImport] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [creatingNew, setCreatingNew] = useState(false);
  const [newName, setNewName] = useState("");
  const [newEmail, setNewEmail] = useState("");
  const [newCircle, setNewCircle] = useState("");

  // Duplicates & merge state
  const [dupCount, setDupCount] = useState(0);
  const [showDupsModal, setShowDupsModal] = useState(false);
  const [showIgnoredDups, setShowIgnoredDups] = useState(false);
  const [dupLoading, setDupLoading] = useState(false);
  const [dupSuggestions, setDupSuggestions] = useState<DuplicateSuggestion[]>([]);
  const [mergePair, setMergePair] = useState<{
    personA: Person;
    personB: Person;
    matchReasons?: DuplicateMatchReason[];
  } | null>(null);
  const [showManualMergePicker, setShowManualMergePicker] = useState(false);
  const [manualMergeQuery, setManualMergeQuery] = useState("");

  const refreshDuplicates = useCallback(
    async (includeIgnored = showIgnoredDups) => {
      setDupLoading(true);
      try {
        const list = await apiClient.listDuplicatePeople(includeIgnored);
        setDupSuggestions(list);
        setDupCount(list.filter((s) => !s.ignored).length);
      } catch {
        // Non-blocking background count
      } finally {
        setDupLoading(false);
      }
    },
    [showIgnoredDups],
  );

  useEffect(() => {
    if (loading || people.length < 2) {
      setDupCount(0);
      setDupSuggestions([]);
      return;
    }
    void refreshDuplicates(showIgnoredDups);
  }, [loading, people.length, showIgnoredDups, refreshDuplicates]);

  const handleIgnorePair = async (personAId: string, personBId: string) => {
    try {
      await apiClient.ignoreDuplicatePair(personAId, personBId);
      onNotify("ok", "Duplicate suggestion ignored.");
      await refreshDuplicates(showIgnoredDups);
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to ignore duplicate pair.",
      );
    }
  };

  const handleUnignorePair = async (personAId: string, personBId: string) => {
    try {
      await apiClient.unignoreDuplicatePair(personAId, personBId);
      onNotify("ok", "Duplicate suggestion restored.");
      await refreshDuplicates(showIgnoredDups);
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to restore duplicate pair.",
      );
    }
  };

  const handleMergedComplete = async (merged: Person, removedId: string) => {
    onPersonDeletedLocal(removedId);
    onPersonUpdatedLocal(merged);
    onSelectPerson(merged.id);
    await onPeopleChanged();
    await refreshDuplicates(showIgnoredDups);
  };

  // Channel creation state
  const [chType, setChType] = useState<string>("email");
  const [chLabel, setChLabel] = useState("");
  const [chValue, setChValue] = useState("");
  const [chPrimary, setChPrimary] = useState(false);
  const [chVerified, setChVerified] = useState(false);
  const [editingChannelId, setEditingChannelId] = useState<string | null>(null);
  const [editChValue, setEditChValue] = useState("");
  const [editChLabel, setEditChLabel] = useState("");
  const [editChType, setEditChType] = useState("email");
  const [editChPrimary, setEditChPrimary] = useState(false);

  // Occasion date creation state
  const [occType, setOccType] = useState<OccasionType>("birthday");
  const [occLabel, setOccLabel] = useState("");
  const [occRawDate, setOccRawDate] = useState("");
  const [occRecurrence, setOccRecurrence] = useState<RecurrenceType>("annual");
  const [occNotes, setOccNotes] = useState("");

  const searchInputRef = useRef<HTMLInputElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const searchIndex = useMemo(() => buildPeopleSearchIndex(people), [people]);
  const circles = useMemo(() => {
    const set = new Set<string>();
    for (const p of people) {
      if (p.circle) {
        set.add(p.circle);
      }
    }
    return Array.from(set).sort((a, b) => a.localeCompare(b));
  }, [people]);

  const filteredEntries = useMemo(
    () => filterAndRankPeople(searchIndex, searchQuery, circleFilter),
    [searchIndex, searchQuery, circleFilter],
  );

  const selectedIndex = useMemo(() => {
    if (!selectedPersonId) {
      return filteredEntries.length > 0 ? 0 : -1;
    }
    const idx = filteredEntries.findIndex((e) => e.person.id === selectedPersonId);
    return idx >= 0 ? idx : filteredEntries.length > 0 ? 0 : -1;
  }, [filteredEntries, selectedPersonId]);

  const selectedPerson =
    selectedIndex >= 0 && selectedIndex < filteredEntries.length
      ? filteredEntries[selectedIndex].person
      : null;

  const [form, setForm] = useState<PersonFormState | null>(null);

  useEffect(() => {
    if (selectedPerson) {
      setForm(formFromPerson(selectedPerson));
      setEditingChannelId(null);
    } else {
      setForm(null);
    }
  }, [selectedPerson?.id, selectedPerson?.updated_at]);

  const handleSavePerson = useCallback(async () => {
    if (!selectedPerson || !form) {
      return;
    }
    const trimmedName = form.name.trim();
    if (!trimmedName) {
      onNotify("err", "Contact name is required.");
      return;
    }
    let keepDays: number | null = null;
    if (form.keep_in_touch_days.trim()) {
      const parsed = Number.parseInt(form.keep_in_touch_days.trim(), 10);
      if (!Number.isFinite(parsed) || parsed < 1 || parsed > 3650) {
        onNotify("err", "Keep-in-touch cadence must be a whole number between 1 and 3650 days.");
        return;
      }
      keepDays = parsed;
    }

    setSaving(true);
    try {
      const updated = await apiClient.updatePerson(selectedPerson.id, {
        name: trimmedName,
        salutation_name: form.salutation_name,
        circle: form.circle,
        household_id: form.household_id || null,
        position: form.position,
        affiliation: form.affiliation,
        geography: form.geography,
        keep_in_touch_days: keepDays,
        connected_date: form.connected_date,
        latest_sample: form.latest_sample,
        history: form.history,
        private_notes: form.private_notes,
        private_notes_url: form.private_notes_url,
        followup_plan: form.followup_plan,
        address_source: form.address_source,
        address_source_url: form.address_source_url,
        evidence: form.evidence,
        evidence_url: form.evidence_url,
      });
      onPersonUpdatedLocal(updated);
      onNotify("ok", `Saved contact "${updated.name}".`);
    } catch (err) {
      onNotify("err", err instanceof ApiError ? err.friendlyMessage : "Failed to save contact.");
    } finally {
      setSaving(false);
    }
  }, [selectedPerson, form, onPersonUpdatedLocal, onNotify]);

  // Global keyboard shortcuts for People view: /, Esc, Alt+Down, Alt+Up, Ctrl+S/Cmd+S
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      const tag = target?.tagName || "";
      const isEditable =
        tag === "INPUT" ||
        tag === "TEXTAREA" ||
        tag === "SELECT" ||
        Boolean(target?.isContentEditable);

      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
        e.preventDefault();
        void handleSavePerson();
        return;
      }

      if (e.key === "/" && !isEditable && !e.ctrlKey && !e.metaKey && !e.altKey) {
        e.preventDefault();
        searchInputRef.current?.focus();
        searchInputRef.current?.select();
        return;
      }

      if (e.key === "Escape") {
        if (searchQuery || document.activeElement === searchInputRef.current) {
          e.preventDefault();
          setSearchQuery("");
          if (document.activeElement === searchInputRef.current) {
            searchInputRef.current?.blur();
          }
        }
        return;
      }

      if (e.altKey && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
        if (filteredEntries.length === 0) {
          return;
        }
        e.preventDefault();
        const delta = e.key === "ArrowDown" ? 1 : -1;
        const baseIdx = selectedIndex >= 0 ? selectedIndex : 0;
        const nextIdx = Math.max(0, Math.min(filteredEntries.length - 1, baseIdx + delta));
        onSelectPerson(filteredEntries[nextIdx].person.id);
      }
    };

    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [filteredEntries, selectedIndex, searchQuery, onSelectPerson, handleSavePerson]);

  const handleCreatePerson = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newName.trim()) {
      onNotify("err", "Enter a name to create a contact.");
      return;
    }
    setSaving(true);
    try {
      const created = await apiClient.createPerson({
        name: newName.trim(),
        salutation_name: newName.trim().split(/\s+/)[0] || "",
        circle: newCircle.trim(),
        channels: newEmail.trim()
          ? [
              {
                channel_type: "email",
                label: "primary",
                value: newEmail.trim(),
                is_primary: true,
              },
            ]
          : [],
      });
      onPersonCreatedLocal(created);
      onSelectPerson(created.id);
      setNewName("");
      setNewEmail("");
      setNewCircle("");
      setCreatingNew(false);
      onNotify("ok", `Created contact "${created.name}".`);
    } catch (err) {
      onNotify("err", err instanceof ApiError ? err.friendlyMessage : "Failed to create contact.");
    } finally {
      setSaving(false);
    }
  };

  const handleDeletePerson = async () => {
    if (!selectedPerson) {
      return;
    }
    setSaving(true);
    try {
      await apiClient.deletePerson(selectedPerson.id);
      onPersonDeletedLocal(selectedPerson.id);
      onNotify("ok", `Deleted contact "${selectedPerson.name}".`);
    } catch (err) {
      onNotify("err", err instanceof ApiError ? err.friendlyMessage : "Failed to delete contact.");
    } finally {
      setSaving(false);
    }
  };

  const handleAddChannel = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedPerson || !chValue.trim()) {
      return;
    }
    setSaving(true);
    try {
      const created = await apiClient.createPersonChannel(selectedPerson.id, {
        channel_type: chType,
        label: chLabel.trim(),
        value: chValue.trim(),
        is_primary: chPrimary,
        verified: chVerified,
      });
      const updatedChannels: PersonChannel[] = selectedPerson.channels
        .map((c) =>
          created.is_primary && c.channel_type === created.channel_type
            ? { ...c, is_primary: false }
            : c,
        )
        .concat(created);
      onPersonUpdatedLocal({ ...selectedPerson, channels: updatedChannels });
      setChLabel("");
      setChValue("");
      setChPrimary(false);
      setChVerified(false);
      onNotify("ok", `Added ${created.channel_type} channel.`);
    } catch (err) {
      onNotify("err", err instanceof ApiError ? err.friendlyMessage : "Failed to add channel.");
    } finally {
      setSaving(false);
    }
  };

  const beginEditChannel = (ch: PersonChannel) => {
    setEditingChannelId(ch.id);
    setEditChType(ch.channel_type);
    setEditChLabel(ch.label);
    setEditChValue(ch.value);
    setEditChPrimary(ch.is_primary);
  };

  const handleSaveChannel = async (channelId: string) => {
    if (!selectedPerson || !editChValue.trim()) {
      return;
    }
    setSaving(true);
    try {
      const updated = await apiClient.updatePersonChannel(channelId, {
        channel_type: editChType,
        label: editChLabel.trim(),
        value: editChValue.trim(),
        is_primary: editChPrimary,
      });
      const nextChannels = selectedPerson.channels.map((c) => {
        if (c.id === updated.id) {
          return updated;
        }
        if (updated.is_primary && c.channel_type === updated.channel_type) {
          return { ...c, is_primary: false };
        }
        return c;
      });
      onPersonUpdatedLocal({ ...selectedPerson, channels: nextChannels });
      setEditingChannelId(null);
      onNotify("ok", "Updated contact channel.");
    } catch (err) {
      onNotify("err", err instanceof ApiError ? err.friendlyMessage : "Failed to update channel.");
    } finally {
      setSaving(false);
    }
  };

  const handleDeleteChannel = async (channelId: string) => {
    if (!selectedPerson) {
      return;
    }
    setSaving(true);
    try {
      await apiClient.deletePersonChannel(channelId);
      onPersonUpdatedLocal({
        ...selectedPerson,
        channels: selectedPerson.channels.filter((c) => c.id !== channelId),
      });
      onNotify("ok", "Removed contact channel.");
    } catch (err) {
      onNotify("err", err instanceof ApiError ? err.friendlyMessage : "Failed to remove channel.");
    } finally {
      setSaving(false);
    }
  };

  const handleAddOccasion = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedPerson || !occRawDate.trim()) {
      onNotify("err", "Provide a date (for example 1985-05-14 or 05-14).");
      return;
    }
    setSaving(true);
    try {
      const created: OccasionDate = await apiClient.createOccasionDate(selectedPerson.id, {
        occasion_type: occType,
        label: occLabel.trim(),
        raw_date: occRawDate.trim(),
        recurrence: occRecurrence,
        notes: occNotes.trim(),
      });
      onPersonUpdatedLocal({
        ...selectedPerson,
        occasions: [...selectedPerson.occasions, created],
      });
      setOccLabel("");
      setOccRawDate("");
      setOccNotes("");
      onNotify("ok", `Added ${created.occasion_type} date.`);
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to add occasion date.",
      );
    } finally {
      setSaving(false);
    }
  };

  const handleDeleteOccasion = async (occasionId: string) => {
    if (!selectedPerson) {
      return;
    }
    setSaving(true);
    try {
      await apiClient.deleteOccasionDate(occasionId);
      onPersonUpdatedLocal({
        ...selectedPerson,
        occasions: selectedPerson.occasions.filter((o) => o.id !== occasionId),
      });
      onNotify("ok", "Removed occasion date.");
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to remove occasion date.",
      );
    } finally {
      setSaving(false);
    }
  };

  const handleImportXlsx = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) {
      return;
    }
    setImporting(true);
    try {
      const stats = await apiClient.importXlsx(file, overwriteImport);
      await onPeopleChanged();
      onNotify("ok", `Imported workbook "${file.name}": ${JSON.stringify(stats)}`);
    } catch (err) {
      onNotify("err", err instanceof ApiError ? err.friendlyMessage : "Workbook import failed.");
    } finally {
      setImporting(false);
      if (fileInputRef.current) {
        fileInputRef.current.value = "";
      }
    }
  };

  const handleExportXlsx = async () => {
    setExporting(true);
    try {
      const filename = await apiClient.downloadXlsx();
      onNotify("ok", `Exported workbook "${filename}".`);
    } catch (err) {
      onNotify("err", err instanceof ApiError ? err.friendlyMessage : "Workbook export failed.");
    } finally {
      setExporting(false);
    }
  };

  return (
    <section aria-label="Contacts and relationship profiles">
      <div className="card" style={{ marginBottom: "0.9rem" }}>
        <div className="section-head" style={{ marginBottom: 0 }}>
          <div>
            <h2 className="section-title">Contacts &amp; Channels</h2>
            <p className="muted">
              Shortcuts: <span className="kbd-hint">/</span> search,{" "}
              <span className="kbd-hint">Esc</span> clear,{" "}
              <span className="kbd-hint">Alt+Down</span>/<span className="kbd-hint">Alt+Up</span>{" "}
              navigate, <span className="kbd-hint">Ctrl+S</span> save.
            </p>
          </div>
          <div className="btn-row">
            <button
              type="button"
              id="newContactToggleBtn"
              className="btn btn-primary btn-sm"
              onClick={() => setCreatingNew((v) => !v)}
            >
              {creatingNew ? "Cancel New Contact" : "+ New Contact"}
            </button>
            <button
              type="button"
              id="duplicatesReviewBtn"
              className="btn btn-sm"
              onClick={() => {
                setShowDupsModal(true);
                void refreshDuplicates(showIgnoredDups);
              }}
            >
              {dupCount > 0 ? `Duplicates (${dupCount})` : "Duplicates"}
            </button>
            <label className="field-inline" style={{ cursor: "pointer" }}>
              <input
                id="xlsxOverwriteCheckbox"
                type="checkbox"
                checked={overwriteImport}
                onChange={(e) => setOverwriteImport(e.target.checked)}
              />
              <span>Overwrite on import</span>
            </label>
            <input
              ref={fileInputRef}
              id="xlsxImportInput"
              type="file"
              accept=".xlsx"
              onChange={handleImportXlsx}
              style={{ display: "none" }}
              aria-label="Import .xlsx workbook"
            />
            <button
              type="button"
              id="importXlsxBtn"
              className="btn btn-sm"
              disabled={importing}
              onClick={() => fileInputRef.current?.click()}
            >
              {importing ? "Importing..." : "Import .xlsx"}
            </button>
            <button
              type="button"
              id="exportXlsxBtn"
              className="btn btn-sm"
              disabled={exporting}
              onClick={handleExportXlsx}
            >
              {exporting ? "Exporting..." : "Export .xlsx"}
            </button>
          </div>
        </div>

        {creatingNew ? (
          <form
            id="createPersonForm"
            onSubmit={handleCreatePerson}
            className="card-section form-grid"
            style={{ marginTop: "0.8rem" }}
          >
            <div className="field">
              <label htmlFor="newPersonName">Full Name</label>
              <input
                id="newPersonName"
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                required
                placeholder="Jordan Rivera"
              />
            </div>
            <div className="field">
              <label htmlFor="newPersonEmail">Primary Email (optional)</label>
              <input
                id="newPersonEmail"
                type="email"
                value={newEmail}
                onChange={(e) => setNewEmail(e.target.value)}
                placeholder="jordan@example.com"
              />
            </div>
            <div className="field">
              <label htmlFor="newPersonCircle">Circle (optional)</label>
              <input
                id="newPersonCircle"
                value={newCircle}
                onChange={(e) => setNewCircle(e.target.value)}
                placeholder="Friends, Mentors, Colleagues"
              />
            </div>
            <div className="field" style={{ justifyContent: "flex-end" }}>
              <button
                type="submit"
                id="createPersonSubmitBtn"
                className="btn btn-primary"
                disabled={saving}
              >
                {saving ? "Creating..." : "Create Contact"}
              </button>
            </div>
          </form>
        ) : null}
      </div>

      {loading && people.length === 0 ? (
        <div className="loading-state" role="status">
          Loading contacts...
        </div>
      ) : error && people.length === 0 ? (
        <div className="error-state" role="alert">
          <p>{error}</p>
          <button
            type="button"
            className="btn"
            style={{ marginTop: "0.6rem" }}
            onClick={() => void onPeopleChanged()}
          >
            Retry
          </button>
        </div>
      ) : (
        <div className="split-layout">
          <aside className="card" aria-label="Contact search and list">
            <div className="search-bar" style={{ marginBottom: "0.55rem" }}>
              <label htmlFor="peopleSearchInput" className="skip-link">
                Search contacts
              </label>
              <input
                ref={searchInputRef}
                id="peopleSearchInput"
                className="search-input"
                type="search"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="Search contacts (press /)..."
                aria-label="Search contacts"
              />
              {searchQuery ? (
                <button
                  type="button"
                  id="clearPeopleSearchBtn"
                  className="btn btn-sm"
                  onClick={() => setSearchQuery("")}
                >
                  Clear
                </button>
              ) : null}
            </div>

            <div className="field" style={{ marginBottom: "0.6rem" }}>
              <label htmlFor="peopleCircleFilter">Circle filter</label>
              <select
                id="peopleCircleFilter"
                value={circleFilter}
                onChange={(e) => setCircleFilter(e.target.value)}
              >
                <option value="">All circles</option>
                {circles.map((c) => (
                  <option key={c} value={c}>
                    {c}
                  </option>
                ))}
              </select>
            </div>

            <p
              id="peopleSearchCount"
              className="muted"
              aria-live="polite"
              style={{ marginBottom: "0.5rem" }}
              data-filtered-count={filteredEntries.length}
              data-total-count={people.length}
            >
              Showing {filteredEntries.length} of {people.length} contacts
            </p>

            {filteredEntries.length === 0 ? (
              <div className="empty-state">
                No contacts match the current filter.
              </div>
            ) : (
              <VirtualList
                items={filteredEntries}
                itemHeight={58}
                height={540}
                selectedIndex={selectedIndex}
                ariaLabel="Filtered contacts"
                getKey={(entry) => entry.person.id}
                renderItem={(entry, idx) => {
                  const isSel = idx === selectedIndex;
                  const metaParts = [
                    entry.person.position,
                    entry.person.affiliation,
                    entry.person.circle,
                  ].filter(Boolean);
                  return (
                    <button
                      type="button"
                      role="option"
                      aria-selected={isSel}
                      data-person-id={entry.person.id}
                      className={`person-row ${isSel ? "selected" : ""}`}
                      onClick={() => onSelectPerson(entry.person.id)}
                    >
                      <span className="person-row-name">{entry.person.name}</span>
                      <span className="person-row-meta">
                        {metaParts.join(" · ") || entry.primaryEmail || "No details"}
                      </span>
                    </button>
                  );
                }}
              />
            )}
          </aside>

          <div className="card" aria-label="Selected contact details">
            {!selectedPerson || !form ? (
              <div className="empty-state">
                Select a contact from the list or create a new contact to view and edit details.
              </div>
            ) : (
              <>
                <div className="section-head">
                  <div>
                    <h2 id="selectedPersonHeading" className="section-title">
                      {selectedPerson.name}
                    </h2>
                    <p id="selectedPersonSubtitle" className="muted">
                      {[selectedPerson.position, selectedPerson.affiliation, selectedPerson.geography]
                        .filter(Boolean)
                        .join(" · ") || "No role or location recorded yet"}
                    </p>
                  </div>
                  <div className="btn-row">
                    <button
                      type="button"
                      id="composeForSelectedPersonBtn"
                      className="btn btn-primary btn-sm"
                      onClick={() => onComposeForPerson(selectedPerson)}
                    >
                      Compose Ad-hoc Card
                    </button>
                    <button
                      type="button"
                      id="logTouchpointForPersonBtn"
                      className="btn btn-sm"
                      onClick={() => onLogTouchpointForPerson(selectedPerson)}
                    >
                      Log Touchpoint
                    </button>
                    <button
                      type="button"
                      id="savePersonBtn"
                      className="btn btn-primary btn-sm"
                      disabled={saving}
                      onClick={() => void handleSavePerson()}
                    >
                      {saving ? "Saving..." : "Save Contact"}
                    </button>
                    <button
                      type="button"
                      id="mergeWithSelectedPersonBtn"
                      className="btn btn-sm"
                      disabled={saving || people.length < 2}
                      onClick={() => {
                        setManualMergeQuery("");
                        setShowManualMergePicker(true);
                      }}
                    >
                      Merge with...
                    </button>
                    <button
                      type="button"
                      id="deletePersonBtn"
                      className="btn btn-danger btn-sm"
                      disabled={saving}
                      onClick={() => void handleDeletePerson()}
                    >
                      Delete
                    </button>
                  </div>
                </div>

                <form
                  onSubmit={(e) => {
                    e.preventDefault();
                    void handleSavePerson();
                  }}
                >
                  <div className="form-grid">
                    <div className="field">
                      <label htmlFor="personNameInput">Name</label>
                      <input
                        id="personNameInput"
                        value={form.name}
                        onChange={(e) => setForm({ ...form, name: e.target.value })}
                        required
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="personSalutationInput">Salutation name</label>
                      <input
                        id="personSalutationInput"
                        value={form.salutation_name}
                        onChange={(e) => setForm({ ...form, salutation_name: e.target.value })}
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="personCircleInput">Circle / Group</label>
                      <input
                        id="personCircleInput"
                        value={form.circle}
                        onChange={(e) => setForm({ ...form, circle: e.target.value })}
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="personHouseholdSelect">Household</label>
                      <select
                        id="personHouseholdSelect"
                        value={form.household_id}
                        onChange={(e) => setForm({ ...form, household_id: e.target.value })}
                      >
                        <option value="">None (individual)</option>
                        {households.map((h) => (
                          <option key={h.id} value={h.id}>
                            {h.name}
                          </option>
                        ))}
                      </select>
                    </div>
                    <div className="field">
                      <label htmlFor="personPositionInput">Position / Role</label>
                      <input
                        id="personPositionInput"
                        value={form.position}
                        onChange={(e) => setForm({ ...form, position: e.target.value })}
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="personAffiliationInput">Organization / Affiliation</label>
                      <input
                        id="personAffiliationInput"
                        value={form.affiliation}
                        onChange={(e) => setForm({ ...form, affiliation: e.target.value })}
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="personGeographyInput">Geography</label>
                      <input
                        id="personGeographyInput"
                        value={form.geography}
                        onChange={(e) => setForm({ ...form, geography: e.target.value })}
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="personKeepInTouchInput">Keep-in-touch cadence (days)</label>
                      <input
                        id="personKeepInTouchInput"
                        type="number"
                        min={1}
                        max={3650}
                        value={form.keep_in_touch_days}
                        onChange={(e) => setForm({ ...form, keep_in_touch_days: e.target.value })}
                        placeholder="e.g. 90"
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="personConnectedDateInput">Connected date</label>
                      <input
                        id="personConnectedDateInput"
                        value={form.connected_date}
                        onChange={(e) => setForm({ ...form, connected_date: e.target.value })}
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="personLatestSampleInput">Latest sample</label>
                      <input
                        id="personLatestSampleInput"
                        value={form.latest_sample}
                        onChange={(e) => setForm({ ...form, latest_sample: e.target.value })}
                      />
                    </div>
                  </div>

                  <div className="card-section form-grid">
                    <div className="field">
                      <label htmlFor="personHistoryInput">Relationship history</label>
                      <textarea
                        id="personHistoryInput"
                        value={form.history}
                        onChange={(e) => setForm({ ...form, history: e.target.value })}
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="personFollowupInput">Follow-up plan</label>
                      <textarea
                        id="personFollowupInput"
                        value={form.followup_plan}
                        onChange={(e) => setForm({ ...form, followup_plan: e.target.value })}
                      />
                    </div>
                  </div>

                  <div className="card-section private-box">
                    <h3 className="section-title" style={{ fontSize: "0.9rem", marginBottom: "0.5rem" }}>
                      Private Context &amp; Sources (never disclosed automatically)
                    </h3>
                    <div className="form-grid">
                      <div className="field">
                        <label htmlFor="personPrivateNotesInput">Private notes</label>
                        <textarea
                          id="personPrivateNotesInput"
                          value={form.private_notes}
                          onChange={(e) => setForm({ ...form, private_notes: e.target.value })}
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="personEvidenceInput">Evidence / Correspondence summary</label>
                        <textarea
                          id="personEvidenceInput"
                          value={form.evidence}
                          onChange={(e) => setForm({ ...form, evidence: e.target.value })}
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="personAddressSourceInput">Address source</label>
                        <input
                          id="personAddressSourceInput"
                          value={form.address_source}
                          onChange={(e) => setForm({ ...form, address_source: e.target.value })}
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="personAddressSourceUrlInput">Address source URL</label>
                        <input
                          id="personAddressSourceUrlInput"
                          value={form.address_source_url}
                          onChange={(e) => setForm({ ...form, address_source_url: e.target.value })}
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="personEvidenceUrlInput">Evidence URL</label>
                        <input
                          id="personEvidenceUrlInput"
                          value={form.evidence_url}
                          onChange={(e) => setForm({ ...form, evidence_url: e.target.value })}
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="personPrivateNotesUrlInput">Private notes URL</label>
                        <input
                          id="personPrivateNotesUrlInput"
                          value={form.private_notes_url}
                          onChange={(e) => setForm({ ...form, private_notes_url: e.target.value })}
                        />
                      </div>
                    </div>
                  </div>
                </form>

                {/* Typed Person Channels */}
                <div className="card-section" aria-label="Contact channels">
                  <div className="section-head">
                    <h3 className="section-title">Channels ({selectedPerson.channels.length})</h3>
                  </div>

                  {selectedPerson.channels.length === 0 ? (
                    <p className="muted" style={{ marginBottom: "0.6rem" }}>
                      No channels recorded yet. Add an email, phone, LinkedIn, or postal address below.
                    </p>
                  ) : (
                    <table className="data-table" style={{ marginBottom: "0.75rem" }}>
                      <thead>
                        <tr>
                          <th>Type</th>
                          <th>Label</th>
                          <th>Value</th>
                          <th>Flags</th>
                          <th>Actions</th>
                        </tr>
                      </thead>
                      <tbody>
                        {selectedPerson.channels.map((ch) => (
                          <tr key={ch.id} data-channel-id={ch.id}>
                            {editingChannelId === ch.id ? (
                              <>
                                <td>
                                  <select
                                    aria-label="Edit channel type"
                                    value={editChType}
                                    onChange={(e) => setEditChType(e.target.value)}
                                  >
                                    {CHANNEL_TYPES.map((t) => (
                                      <option key={t} value={t}>
                                        {t}
                                      </option>
                                    ))}
                                  </select>
                                </td>
                                <td>
                                  <input
                                    aria-label="Edit channel label"
                                    value={editChLabel}
                                    onChange={(e) => setEditChLabel(e.target.value)}
                                  />
                                </td>
                                <td>
                                  <input
                                    id="editChannelValueInput"
                                    aria-label="Edit channel value"
                                    value={editChValue}
                                    onChange={(e) => setEditChValue(e.target.value)}
                                  />
                                </td>
                                <td>
                                  <label className="field-inline">
                                    <input
                                      type="checkbox"
                                      checked={editChPrimary}
                                      onChange={(e) => setEditChPrimary(e.target.checked)}
                                    />
                                    Primary
                                  </label>
                                </td>
                                <td className="btn-row">
                                  <button
                                    type="button"
                                    id="saveChannelEditBtn"
                                    className="btn btn-primary btn-sm"
                                    disabled={saving}
                                    onClick={() => void handleSaveChannel(ch.id)}
                                  >
                                    Save
                                  </button>
                                  <button
                                    type="button"
                                    className="btn btn-sm"
                                    onClick={() => setEditingChannelId(null)}
                                  >
                                    Cancel
                                  </button>
                                </td>
                              </>
                            ) : (
                              <>
                                <td>
                                  <span className="pill pill-neutral">{ch.channel_type}</span>
                                </td>
                                <td>{ch.label || "-"}</td>
                                <td>{ch.value}</td>
                                <td>
                                  {ch.is_primary ? <span className="pill pill-info">Primary</span> : null}{" "}
                                  {ch.verified ? <span className="pill pill-ok">Verified</span> : null}
                                </td>
                                <td className="btn-row">
                                  <button
                                    type="button"
                                    className="btn btn-sm"
                                    onClick={() => beginEditChannel(ch)}
                                  >
                                    Edit
                                  </button>
                                  <button
                                    type="button"
                                    className="btn btn-danger btn-sm"
                                    disabled={saving}
                                    onClick={() => void handleDeleteChannel(ch.id)}
                                  >
                                    Remove
                                  </button>
                                </td>
                              </>
                            )}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  )}

                  <form onSubmit={handleAddChannel} className="form-grid" id="addChannelForm">
                    <div className="field">
                      <label htmlFor="newChannelType">Channel type</label>
                      <select
                        id="newChannelType"
                        value={chType}
                        onChange={(e) => setChType(e.target.value)}
                      >
                        {CHANNEL_TYPES.map((t) => (
                          <option key={t} value={t}>
                            {t}
                          </option>
                        ))}
                      </select>
                    </div>
                    <div className="field">
                      <label htmlFor="newChannelLabel">Label</label>
                      <input
                        id="newChannelLabel"
                        value={chLabel}
                        onChange={(e) => setChLabel(e.target.value)}
                        placeholder="personal, work, mobile"
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="newChannelValue">Value</label>
                      <input
                        id="newChannelValue"
                        value={chValue}
                        onChange={(e) => setChValue(e.target.value)}
                        placeholder="alex@example.com or https://..."
                        required
                      />
                    </div>
                    <div className="field" style={{ justifyContent: "flex-end" }}>
                      <div className="btn-row">
                        <label className="field-inline">
                          <input
                            id="newChannelPrimary"
                            type="checkbox"
                            checked={chPrimary}
                            onChange={(e) => setChPrimary(e.target.checked)}
                          />
                          Primary
                        </label>
                        <label className="field-inline">
                          <input
                            id="newChannelVerified"
                            type="checkbox"
                            checked={chVerified}
                            onChange={(e) => setChVerified(e.target.checked)}
                          />
                          Verified
                        </label>
                        <button
                          type="submit"
                          id="addChannelSubmitBtn"
                          className="btn btn-primary btn-sm"
                          disabled={saving}
                        >
                          Add Channel
                        </button>
                      </div>
                    </div>
                  </form>
                </div>

                {/* Occasion Dates */}
                <div className="card-section" aria-label="Occasion dates">
                  <div className="section-head">
                    <h3 className="section-title">
                      Occasion Dates ({selectedPerson.occasions.length})
                    </h3>
                  </div>

                  {selectedPerson.occasions.length === 0 ? (
                    <p className="muted" style={{ marginBottom: "0.6rem" }}>
                      No birthdays, anniversaries, or follow-up reminders recorded yet.
                    </p>
                  ) : (
                    <table className="data-table" style={{ marginBottom: "0.75rem" }}>
                      <thead>
                        <tr>
                          <th>Type</th>
                          <th>Label</th>
                          <th>Date</th>
                          <th>Recurrence</th>
                          <th>Notes</th>
                          <th>Actions</th>
                        </tr>
                      </thead>
                      <tbody>
                        {selectedPerson.occasions.map((occ) => (
                          <tr key={occ.id}>
                            <td>
                              <span className="pill pill-info">{occ.occasion_type}</span>
                            </td>
                            <td>{occ.label || "-"}</td>
                            <td>
                              {occ.raw_date ||
                                [occ.year, occ.month, occ.day].filter((x) => x !== null).join("-")}
                            </td>
                            <td>{occ.recurrence}</td>
                            <td>{occ.notes || "-"}</td>
                            <td>
                              <button
                                type="button"
                                className="btn btn-danger btn-sm"
                                disabled={saving}
                                onClick={() => void handleDeleteOccasion(occ.id)}
                              >
                                Remove
                              </button>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  )}

                  <form onSubmit={handleAddOccasion} className="form-grid" id="addOccasionForm">
                    <div className="field">
                      <label htmlFor="newOccasionType">Occasion type</label>
                      <select
                        id="newOccasionType"
                        value={occType}
                        onChange={(e) => setOccType(e.target.value as OccasionType)}
                      >
                        {OCCASION_TYPES.map((t) => (
                          <option key={t} value={t}>
                            {t}
                          </option>
                        ))}
                      </select>
                    </div>
                    <div className="field">
                      <label htmlFor="newOccasionLabel">Label</label>
                      <input
                        id="newOccasionLabel"
                        value={occLabel}
                        onChange={(e) => setOccLabel(e.target.value)}
                        placeholder="Birthday, Work anniversary"
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="newOccasionDate">Date (YYYY-MM-DD or MM-DD)</label>
                      <input
                        id="newOccasionDate"
                        value={occRawDate}
                        onChange={(e) => setOccRawDate(e.target.value)}
                        placeholder="1985-05-14"
                        required
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="newOccasionRecurrence">Recurrence</label>
                      <select
                        id="newOccasionRecurrence"
                        value={occRecurrence}
                        onChange={(e) => setOccRecurrence(e.target.value as RecurrenceType)}
                      >
                        <option value="annual">annual</option>
                        <option value="none">none</option>
                      </select>
                    </div>
                    <div className="field">
                      <label htmlFor="newOccasionNotes">Notes</label>
                      <input
                        id="newOccasionNotes"
                        value={occNotes}
                        onChange={(e) => setOccNotes(e.target.value)}
                      />
                    </div>
                    <div className="field" style={{ justifyContent: "flex-end" }}>
                      <button
                        type="submit"
                        id="addOccasionSubmitBtn"
                        className="btn btn-primary btn-sm"
                        disabled={saving}
                      >
                        Add Occasion
                      </button>
                    </div>
                  </form>
                </div>
              </>
            )}
          </div>
        </div>
      )}

      {showDupsModal ? (
        <div
          className="dialog-backdrop"
          role="dialog"
          aria-modal="true"
          aria-labelledby="duplicatesModalTitle"
        >
          <div
            className="dialog-card"
            style={{ maxWidth: "760px", maxHeight: "88vh", overflowY: "auto" }}
          >
            <div className="section-head" style={{ marginBottom: "0.75rem" }}>
              <div>
                <h3 id="duplicatesModalTitle" className="section-title">
                  Possible Duplicate Contacts
                </h3>
                <p className="muted">
                  Matched by identical names, email addresses, LinkedIn, Facebook, Instagram,
                  website, or phone numbers.
                </p>
              </div>
              <button
                type="button"
                className="btn btn-sm"
                onClick={() => setShowDupsModal(false)}
              >
                Close
              </button>
            </div>

            <div style={{ marginBottom: "0.75rem" }}>
              <label className="field-inline" style={{ cursor: "pointer" }}>
                <input
                  id="showIgnoredDupsCheckbox"
                  type="checkbox"
                  checked={showIgnoredDups}
                  onChange={(e) => setShowIgnoredDups(e.target.checked)}
                />
                Show ignored pairs
              </label>
            </div>

            {dupLoading ? (
              <div className="loading-state" role="status">
                Scanning contacts for duplicates...
              </div>
            ) : dupSuggestions.length === 0 ? (
              <div className="empty-state">
                {showIgnoredDups
                  ? "No duplicate suggestions (active or ignored)."
                  : "No active duplicate suggestions found."}
              </div>
            ) : (
              <div>
                {dupSuggestions.map((sug) => {
                  const fullA = people.find((p) => p.id === sug.person_a_id);
                  const fullB = people.find((p) => p.id === sug.person_b_id);
                  return (
                    <div
                      key={`${sug.person_a_id}:${sug.person_b_id}`}
                      data-dup-pair={`${sug.person_a_id}:${sug.person_b_id}`}
                      className="card-section"
                      style={{
                        marginBottom: "0.6rem",
                        opacity: sug.ignored ? 0.72 : 1,
                      }}
                    >
                      <div
                        style={{
                          display: "flex",
                          justifyContent: "space-between",
                          alignItems: "flex-start",
                          gap: "0.75rem",
                        }}
                      >
                        <div>
                          <div>
                            <strong>{sug.person_a.name}</strong>{" "}
                            <span className="muted">and</span>{" "}
                            <strong>{sug.person_b.name}</strong>{" "}
                            {sug.ignored ? <span className="pill pill-neutral">Ignored</span> : null}
                          </div>
                          <div className="muted" style={{ fontSize: "0.82rem", marginTop: "0.2rem" }}>
                            Left: {[sug.person_a.circle, sug.person_a.affiliation, sug.person_a.primary_email].filter(Boolean).join(" | ") || sug.person_a_id}
                          </div>
                          <div className="muted" style={{ fontSize: "0.82rem" }}>
                            Right: {[sug.person_b.circle, sug.person_b.affiliation, sug.person_b.primary_email].filter(Boolean).join(" | ") || sug.person_b_id}
                          </div>
                          <div style={{ display: "flex", gap: "0.3rem", flexWrap: "wrap", marginTop: "0.35rem" }}>
                            {sug.match_reasons.map((r, idx) => (
                              <span key={`${r.kind}-${idx}`} className="pill pill-info">
                                {r.label}
                              </span>
                            ))}
                          </div>
                        </div>
                        <div className="btn-row" style={{ flexShrink: 0 }}>
                          {fullA && fullB ? (
                            <button
                              type="button"
                              className="btn btn-primary btn-sm"
                              onClick={() => {
                                setShowDupsModal(false);
                                setMergePair({
                                  personA: fullA,
                                  personB: fullB,
                                  matchReasons: sug.match_reasons,
                                });
                              }}
                            >
                              Review &amp; Merge
                            </button>
                          ) : null}
                          {sug.ignored ? (
                            <button
                              type="button"
                              className="btn btn-sm"
                              onClick={() => void handleUnignorePair(sug.person_a_id, sug.person_b_id)}
                            >
                              Restore
                            </button>
                          ) : (
                            <button
                              type="button"
                              className="btn btn-sm"
                              onClick={() => void handleIgnorePair(sug.person_a_id, sug.person_b_id)}
                            >
                              Ignore
                            </button>
                          )}
                        </div>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </div>
      ) : null}

      {showManualMergePicker && selectedPerson ? (
        <div
          className="dialog-backdrop"
          role="dialog"
          aria-modal="true"
          aria-labelledby="manualMergePickerTitle"
        >
          <div className="dialog-card" style={{ maxWidth: "560px", maxHeight: "82vh", overflowY: "auto" }}>
            <div className="section-head" style={{ marginBottom: "0.75rem" }}>
              <div>
                <h3 id="manualMergePickerTitle" className="section-title">
                  Merge "{selectedPerson.name}" with...
                </h3>
                <p className="muted">Choose another contact to merge with this one.</p>
              </div>
              <button
                type="button"
                className="btn btn-sm"
                onClick={() => setShowManualMergePicker(false)}
              >
                Cancel
              </button>
            </div>
            <div className="field" style={{ marginBottom: "0.75rem" }}>
              <input
                type="search"
                value={manualMergeQuery}
                onChange={(e) => setManualMergeQuery(e.target.value)}
                placeholder="Filter contacts by name or email..."
                autoFocus
              />
            </div>
            <div>
              {people
                .filter((p) => p.id !== selectedPerson.id)
                .filter((p) => {
                  const q = manualMergeQuery.trim().toLowerCase();
                  if (!q) {
                    return true;
                  }
                  return (
                    p.name.toLowerCase().includes(q) ||
                    p.affiliation.toLowerCase().includes(q) ||
                    p.channels.some((c) => c.value.toLowerCase().includes(q))
                  );
                })
                .slice(0, 40)
                .map((candidate) => (
                  <div
                    key={candidate.id}
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      alignItems: "center",
                      gap: "0.5rem",
                      borderTop: "1px solid var(--rule)",
                      padding: "0.45rem 0",
                    }}
                  >
                    <div>
                      <strong>{candidate.name}</strong>
                      <div className="muted" style={{ fontSize: "0.8rem" }}>
                        {[candidate.circle, candidate.affiliation, candidate.channels.find((c) => c.channel_type === "email")?.value]
                          .filter(Boolean)
                          .join(" | ") || candidate.id}
                      </div>
                    </div>
                    <button
                      type="button"
                      className="btn btn-primary btn-sm"
                      onClick={() => {
                        setShowManualMergePicker(false);
                        setMergePair({ personA: selectedPerson, personB: candidate });
                      }}
                    >
                      Select
                    </button>
                  </div>
                ))}
            </div>
          </div>
        </div>
      ) : null}

      {mergePair ? (
        <MergePeopleModal
          personA={mergePair.personA}
          personB={mergePair.personB}
          households={households}
          matchReasons={mergePair.matchReasons}
          onClose={() => setMergePair(null)}
          onMerged={handleMergedComplete}
          onIgnore={handleIgnorePair}
          onNotify={onNotify}
        />
      ) : null}
    </section>
  );
};
