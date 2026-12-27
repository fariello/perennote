import React, { useCallback, useEffect, useState } from "react";
import { ApiError, apiClient } from "./api/client";
import type {
  Campaign,
  CampaignItem,
  Household,
  LLMBackend,
  MediaAsset,
  Person,
  SignerGroup,
  StudioConfig,
  StudioViewId,
} from "./types/api";
import { BannerMessage, StatusBanner } from "./components/StatusBanner";
import { PeopleView } from "./views/PeopleView";
import { DirectoryView } from "./views/DirectoryView";
import { HouseholdsView } from "./views/HouseholdsView";
import { TodayUpcomingView } from "./views/TodayUpcomingView";
import { CampaignsView } from "./views/CampaignsView";
import { ComposerLaunchContext, ComposerView } from "./views/ComposerView";
import { SignersMediaView } from "./views/SignersMediaView";
import { TimelineView } from "./views/TimelineView";
import { SettingsView } from "./views/SettingsView";

const NAV_ITEMS: Array<{ id: StudioViewId; label: string }> = [
  { id: "people", label: "People" },
  { id: "today", label: "Today & Upcoming" },
  { id: "directory", label: "Directory" },
  { id: "households", label: "Households" },
  { id: "campaigns", label: "Campaigns" },
  { id: "composer", label: "Composer" },
  { id: "signers", label: "Signers & Media" },
  { id: "timeline", label: "Timeline" },
  { id: "settings", label: "Settings" },
];

export const App: React.FC = () => {
  const [activeView, setActiveView] = useState<StudioViewId>("people");
  const [config, setConfig] = useState<StudioConfig | null>(null);
  const [people, setPeople] = useState<Person[]>([]);
  const [households, setHouseholds] = useState<Household[]>([]);
  const [campaigns, setCampaigns] = useState<Campaign[]>([]);
  const [signerGroups, setSignerGroups] = useState<SignerGroup[]>([]);
  const [mediaAssets, setMediaAssets] = useState<MediaAsset[]>([]);
  const [llmBackends, setLlmBackends] = useState<LLMBackend[]>([]);
  const [selectedPersonId, setSelectedPersonId] = useState<string | null>(null);
  const [timelinePersonId, setTimelinePersonId] = useState<string | null>(null);
  const [composerLaunch, setComposerLaunch] = useState<ComposerLaunchContext | null>(null);

  const [bootLoading, setBootLoading] = useState(true);
  const [bootError, setBootError] = useState<string | null>(null);
  const [banner, setBanner] = useState<BannerMessage | null>(null);

  const notify = useCallback((kind: BannerMessage["kind"], text: string) => {
    setBanner({ kind, text });
  }, []);

  const loadConfig = useCallback(async () => {
    const cfg = await apiClient.getConfig();
    setConfig(cfg);
  }, []);

  const loadPeople = useCallback(async () => {
    const list = await apiClient.listPeople();
    setPeople(list);
    setSelectedPersonId((prev) => (prev && list.some((p) => p.id === prev) ? prev : list[0]?.id || null));
  }, []);

  const loadHouseholds = useCallback(async () => {
    const list = await apiClient.listHouseholds();
    setHouseholds(list);
  }, []);

  const loadCampaigns = useCallback(async () => {
    const list = await apiClient.listCampaigns();
    setCampaigns(list);
  }, []);

  const loadSignersAndMedia = useCallback(async () => {
    const [groupsList, mediaList] = await Promise.all([
      apiClient.listSignerGroups(),
      apiClient.listMediaAssets(),
    ]);
    setSignerGroups(groupsList);
    setMediaAssets(mediaList);
  }, []);

  const loadLlmBackends = useCallback(async () => {
    const res = await apiClient.listLlmBackends();
    setLlmBackends(res.backends);
  }, []);

  const bootstrap = useCallback(async () => {
    setBootLoading(true);
    setBootError(null);
    try {
      const cfg = await apiClient.getConfig();
      setConfig(cfg);
      const [
        peopleList,
        householdList,
        campaignList,
        groupsList,
        mediaList,
        llmRes,
      ] = await Promise.all([
        apiClient.listPeople(),
        apiClient.listHouseholds(),
        apiClient.listCampaigns(),
        apiClient.listSignerGroups(),
        apiClient.listMediaAssets(),
        apiClient.listLlmBackends(),
      ]);
      setPeople(peopleList);
      setHouseholds(householdList);
      setCampaigns(campaignList);
      setSignerGroups(groupsList);
      setMediaAssets(mediaList);
      setLlmBackends(llmRes.backends);
      setSelectedPersonId((prev) =>
        prev && peopleList.some((p) => p.id === prev) ? prev : peopleList[0]?.id || null,
      );
    } catch (err) {
      const msg =
        err instanceof ApiError
          ? err.friendlyMessage
          : "Unable to initialize Perennote Studio.";
      setBootError(msg);
      notify("err", msg);
    } finally {
      setBootLoading(false);
    }
  }, [notify]);

  useEffect(() => {
    void bootstrap();
  }, [bootstrap]);

  const handlePersonUpdatedLocal = useCallback((updated: Person) => {
    setPeople((prev) => prev.map((p) => (p.id === updated.id ? updated : p)));
  }, []);

  const handlePersonCreatedLocal = useCallback((created: Person) => {
    setPeople((prev) => [created, ...prev]);
  }, []);

  const handlePersonDeletedLocal = useCallback((deletedId: string) => {
    setPeople((prev) => {
      const next = prev.filter((p) => p.id !== deletedId);
      setSelectedPersonId((curr) => (curr === deletedId ? next[0]?.id || null : curr));
      return next;
    });
  }, []);

  const handleComposeForPerson = useCallback((person: Person) => {
    setComposerLaunch({
      personId: person.id,
      campaignItemId: null,
      occasionType: "personal",
      nonce: Date.now(),
    });
    setActiveView("composer");
  }, []);

  const handleComposeForPersonId = useCallback((personId: string, occasionType?: string) => {
    setComposerLaunch({
      personId,
      campaignItemId: null,
      occasionType: occasionType || "personal",
      nonce: Date.now(),
    });
    setActiveView("composer");
  }, []);

  const handleComposeForHousehold = useCallback((household: Household) => {
    setComposerLaunch({
      householdId: household.id,
      campaignItemId: null,
      occasionType: "holiday",
      nonce: Date.now(),
    });
    setActiveView("composer");
  }, []);

  const handleComposeForCampaignItem = useCallback((campaign: Campaign, item: CampaignItem) => {
    setComposerLaunch({
      personId: item.person_id,
      householdId: item.household_id,
      campaignItemId: item.id,
      occasionType: campaign.occasion_type,
      template: campaign.default_template,
      noteIdea: item.approved_detail || item.note_idea,
      nonce: Date.now(),
    });
    setActiveView("composer");
  }, []);

  const handleLogTouchpointForPerson = useCallback((person: Person) => {
    setTimelinePersonId(person.id);
    setActiveView("timeline");
  }, []);

  const handleLogTouchpointForPersonId = useCallback((personId: string) => {
    setTimelinePersonId(personId);
    setActiveView("timeline");
  }, []);

  const handleOpenPerson = useCallback((personId: string) => {
    setSelectedPersonId(personId);
    setActiveView("people");
  }, []);

  return (
    <div className="app-shell">
      <a className="skip-link" href="#mainContent">
        Skip to main content
      </a>

      <header className="app-header">
        <div className="brand">
          <span className="brand-title">Perennote</span>
          <span className="brand-subtitle">
            {config?.workspace_name || "Personal Relationship Studio"}
          </span>
        </div>

        <nav className="mode-nav" aria-label="Studio sections">
          {NAV_ITEMS.map((item) => (
            <button
              key={item.id}
              type="button"
              id={`nav-${item.id}`}
              className={`mode-btn ${activeView === item.id ? "active" : ""}`}
              aria-current={activeView === item.id ? "page" : undefined}
              onClick={() => setActiveView(item.id)}
            >
              {item.label}
            </button>
          ))}
        </nav>

        <div className="header-meta">
          <span className="pill pill-info">{people.length} people</span>
          {config ? (
            <span className={`pill ${config.smtp_configured ? "pill-ok" : "pill-warn"}`}>
              {config.smtp_configured ? "SMTP ready" : "SMTP unset"}
            </span>
          ) : null}
        </div>
      </header>

      <StatusBanner banner={banner} onDismiss={() => setBanner(null)} />

      <main id="mainContent" className="main-content">
        {bootError && !config ? (
          <div className="error-state" role="alert">
            <h2 className="section-title" style={{ marginBottom: "0.4rem" }}>
              Could not load Perennote Studio
            </h2>
            <p style={{ marginBottom: "0.8rem" }}>{bootError}</p>
            <button type="button" className="btn btn-primary" onClick={() => void bootstrap()}>
              Retry Connection
            </button>
          </div>
        ) : (
          <>
            {activeView === "people" ? (
              <PeopleView
                people={people}
                households={households}
                loading={bootLoading}
                error={bootError}
                selectedPersonId={selectedPersonId}
                onSelectPerson={setSelectedPersonId}
                onPeopleChanged={async () => {
                  await Promise.all([loadPeople(), loadHouseholds()]);
                }}
                onPersonUpdatedLocal={handlePersonUpdatedLocal}
                onPersonCreatedLocal={handlePersonCreatedLocal}
                onPersonDeletedLocal={handlePersonDeletedLocal}
                onComposeForPerson={handleComposeForPerson}
                onLogTouchpointForPerson={handleLogTouchpointForPerson}
                onNotify={notify}
              />
            ) : null}

            {activeView === "today" ? (
              <TodayUpcomingView
                onComposeForPersonId={handleComposeForPersonId}
                onLogTouchpointForPersonId={handleLogTouchpointForPersonId}
                onOpenPerson={handleOpenPerson}
              />
            ) : null}

            {activeView === "directory" ? (
              <DirectoryView
                campaigns={campaigns}
                onPromoted={(person) => {
                  setPeople((prev) =>
                    prev.some((p) => p.id === person.id)
                      ? prev.map((p) => (p.id === person.id ? person : p))
                      : [person, ...prev],
                  );
                }}
                onOpenPerson={handleOpenPerson}
                onNotify={notify}
              />
            ) : null}

            {activeView === "households" ? (
              <HouseholdsView
                households={households}
                people={people}
                loading={bootLoading}
                onHouseholdsChanged={async () => {
                  await Promise.all([loadHouseholds(), loadPeople()]);
                }}
                onComposeForHousehold={handleComposeForHousehold}
                onNotify={notify}
              />
            ) : null}

            {activeView === "campaigns" ? (
              <CampaignsView
                campaigns={campaigns}
                people={people}
                households={households}
                templates={config?.templates || []}
                loading={bootLoading}
                onCampaignsChanged={loadCampaigns}
                onComposeForCampaignItem={handleComposeForCampaignItem}
                onNotify={notify}
              />
            ) : null}

            {activeView === "composer" ? (
              <ComposerView
                config={config}
                people={people}
                households={households}
                signerGroups={signerGroups}
                mediaAssets={mediaAssets}
                llmBackends={llmBackends}
                launchContext={composerLaunch}
                onOpenSettings={() => setActiveView("settings")}
                onOpenSignersMedia={() => setActiveView("signers")}
                onActivityChanged={async () => {
                  await Promise.all([loadPeople(), loadCampaigns()]);
                }}
                onNotify={notify}
              />
            ) : null}

            {activeView === "signers" ? (
              <SignersMediaView
                signerGroups={signerGroups}
                mediaAssets={mediaAssets}
                onDataChanged={loadSignersAndMedia}
                onNotify={notify}
              />
            ) : null}

            {activeView === "timeline" ? (
              <TimelineView
                people={people}
                households={households}
                initialPersonId={timelinePersonId}
                onInteractionLogged={loadPeople}
                onNotify={notify}
              />
            ) : null}

            {activeView === "settings" ? (
              <SettingsView
                config={config}
                signerGroups={signerGroups}
                llmBackends={llmBackends}
                onConfigReload={loadConfig}
                onLlmBackendsChanged={async () => {
                  await Promise.all([loadLlmBackends(), loadConfig()]);
                }}
                onSignerGroupsChanged={loadSignersAndMedia}
                onNotify={notify}
              />
            ) : null}
          </>
        )}
      </main>
    </div>
  );
};
