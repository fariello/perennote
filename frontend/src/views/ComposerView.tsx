import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError, apiClient } from "../api/client";
import type {
  CardDraft,
  GenerationJob,
  GenerationVariant,
  Household,
  JobSseSnapshot,
  LLMBackend,
  MediaAsset,
  Person,
  PhotoLayout,
  ScheduledJob,
  SignerGroup,
  StudioConfig,
} from "../types/api";
import { getPrimaryEmail } from "../utils/searchIndex";
import { PreviewMode, SandboxedPreview } from "../components/SandboxedPreview";
import { ScheduleSendDialog } from "../components/ScheduleSendDialog";
import { SocialShareDrawer } from "../components/SocialShareDrawer";

export interface ComposerLaunchContext {
  personId?: string | null;
  householdId?: string | null;
  campaignItemId?: string | null;
  occasionType?: string;
  template?: string;
  noteIdea?: string;
  nonce: number;
}

interface ComposerViewProps {
  config: StudioConfig | null;
  people: Person[];
  households: Household[];
  signerGroups: SignerGroup[];
  mediaAssets: MediaAsset[];
  llmBackends: LLMBackend[];
  launchContext: ComposerLaunchContext | null;
  onOpenSettings: () => void;
  onOpenSignersMedia: () => void;
  onActivityChanged: () => Promise<void>;
  onNotify: (kind: "ok" | "err" | "warn" | "info", text: string) => void;
}

function parseToAddrsText(raw: string): string[] {
  return raw
    .split(/[\n,]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function parseParagraphs(raw: string): string[] {
  return raw
    .split(/\n\s*\n/)
    .map((p) => p.trim())
    .filter(Boolean);
}

export const ComposerView: React.FC<ComposerViewProps> = ({
  config,
  people,
  households,
  signerGroups,
  mediaAssets,
  llmBackends,
  launchContext,
  onOpenSettings,
  onOpenSignersMedia,
  onActivityChanged,
  onNotify,
}) => {
  const [drafts, setDrafts] = useState<CardDraft[]>([]);
  const [draftFilter, setDraftFilter] = useState<"all" | "ad_hoc" | "campaign">("all");
  const [scheduledJobs, setScheduledJobs] = useState<ScheduledJob[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);

  // Active draft editor fields
  const [activeDraftId, setActiveDraftId] = useState<string | null>(null);
  const [campaignItemId, setCampaignItemId] = useState<string | null>(null);
  const [targetKind, setTargetKind] = useState<"person" | "household">("person");
  const [targetId, setTargetId] = useState("");
  const [signerGroupId, setSignerGroupId] = useState<string>("");
  const [photoMediaAssetId, setPhotoMediaAssetId] = useState<string>("");
  const [photoLayout, setPhotoLayout] = useState<PhotoLayout>("none");
  const [photoCaption, setPhotoCaption] = useState("");
  const [occasionType, setOccasionType] = useState("personal");
  const [templateId, setTemplateId] = useState("holiday-classic");
  const [footerStyle, setFooterStyle] = useState("personal");
  const [includeSignature, setIncludeSignature] = useState(true);
  const [toAddrsText, setToAddrsText] = useState("");
  const [subject, setSubject] = useState("");
  const [title, setTitle] = useState("");
  const [subtitle, setSubtitle] = useState("");
  const [salutation, setSalutation] = useState("");
  const [bodyText, setBodyText] = useState("");
  const [closing, setClosing] = useState("Warmly,");

  // Preview state
  const [previewMode, setPreviewMode] = useState<PreviewMode>("desktop");
  const [previewHtml, setPreviewHtml] = useState("");
  const [previewText, setPreviewText] = useState("");
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const previewAbortRef = useRef<AbortController | null>(null);

  // Send / Schedule dialog state
  const [dialogOpen, setDialogOpen] = useState(false);
  const [dialogAction, setDialogAction] = useState<"send" | "schedule">("schedule");
  const [deliveryBusy, setDeliveryBusy] = useState(false);
  const [socialDrawerOpen, setSocialDrawerOpen] = useState(false);

  // LLM draft generation + SSE state
  const [selectedBackendId, setSelectedBackendId] = useState("");
  const [approvedContext, setApprovedContext] = useState("");
  const [privateContext, setPrivateContext] = useState("");
  const [userGuidance, setUserGuidance] = useState("");
  const [includeWritingStyle, setIncludeWritingStyle] = useState(true);
  const [genBusy, setGenBusy] = useState(false);
  const [genJob, setGenJob] = useState<GenerationJob | null>(null);
  const [genStatusText, setGenStatusText] = useState("");
  const [genError, setGenError] = useState<string | null>(null);
  const [genVariants, setGenVariants] = useState<GenerationVariant[]>([]);
  const eventSourceRef = useRef<EventSource | null>(null);
  const subjectInputRef = useRef<HTMLInputElement | null>(null);
  const bodyInputRef = useRef<HTMLTextAreaElement | null>(null);

  const enabledLlmBackends = useMemo(
    () => llmBackends.filter((b) => b.enabled),
    [llmBackends],
  );

  const closeActiveEventSource = useCallback(() => {
    if (eventSourceRef.current) {
      eventSourceRef.current.close();
      eventSourceRef.current = null;
    }
  }, []);

  useEffect(() => {
    return () => {
      closeActiveEventSource();
    };
  }, [closeActiveEventSource]);

  useEffect(() => {
    if (enabledLlmBackends.length === 0) {
      setSelectedBackendId("");
      return;
    }
    if (selectedBackendId && enabledLlmBackends.some((b) => b.id === selectedBackendId)) {
      return;
    }
    const defBackend =
      enabledLlmBackends.find((b) => b.is_default) ||
      enabledLlmBackends.find((b) => b.id === config?.llm_default_backend_id) ||
      enabledLlmBackends[0];
    setSelectedBackendId(defBackend.id);
  }, [enabledLlmBackends, selectedBackendId, config?.llm_default_backend_id]);

  const activeSignerGroup = useMemo(() => {
    if (signerGroupId) {
      return signerGroups.find((g) => g.id === signerGroupId) || null;
    }
    return signerGroups.find((g) => g.is_default) || null;
  }, [signerGroups, signerGroupId]);

  const handleStartGeneration = async () => {
    if (enabledLlmBackends.length === 0) {
      return;
    }
    closeActiveEventSource();
    setGenBusy(true);
    setGenError(null);
    setGenVariants([]);
    setGenStatusText("Queueing draft generation job...");

    try {
      const chosenBackendId =
        enabledLlmBackends.length === 1
          ? enabledLlmBackends[0].id
          : selectedBackendId || enabledLlmBackends[0].id;

      const created = await apiClient.createGenerationJob({
        llm_backend_id: chosenBackendId,
        card_draft_id: activeDraftId || undefined,
        person_id: !activeDraftId && targetKind === "person" ? targetId || undefined : undefined,
        household_id:
          !activeDraftId && targetKind === "household" ? targetId || undefined : undefined,
        signer_group_id: signerGroupId || undefined,
        occasion_type: occasionType || "personal",
        approved_context: approvedContext,
        private_context: privateContext,
        include_writing_style: includeWritingStyle,
        user_guidance: userGuidance,
      });

      setGenJob(created);
      setGenStatusText(`Generation job ${created.status}...`);

      const es = apiClient.openJobEventSource(created.id);
      eventSourceRef.current = es;

      const handleTerminalFetch = async (snapshot: JobSseSnapshot) => {
        closeActiveEventSource();
        try {
          const finalJob = await apiClient.getGenerationJob(created.id);
          setGenJob(finalJob);
          if (finalJob.status === "succeeded") {
            setGenVariants(finalJob.variants || []);
            setGenStatusText(
              `Generated ${finalJob.variants.length} editable draft variants. Review and pick one below.`,
            );
            setGenError(null);
          } else {
            const msg =
              finalJob.error ||
              snapshot.error ||
              (finalJob.status === "timed_out"
                ? "Draft generation timed out. You can retry or continue editing manually."
                : "Draft generation failed. You can retry or continue editing manually.");
            setGenError(msg);
            setGenStatusText(`Generation ${finalJob.status}.`);
          }
        } catch (fetchErr) {
          const msg =
            fetchErr instanceof ApiError
              ? fetchErr.friendlyMessage
              : "Could not load generated variants.";
          setGenError(msg);
          setGenStatusText("Generation check failed.");
        } finally {
          setGenBusy(false);
        }
      };

      es.addEventListener("status", (evt: Event) => {
        const msgEvt = evt as MessageEvent<string>;
        try {
          const snap = JSON.parse(msgEvt.data) as JobSseSnapshot;
          setGenStatusText(`Generation status: ${snap.status}`);
          setGenJob((prev) =>
            prev
              ? {
                  ...prev,
                  status: snap.status,
                  error: snap.error || prev.error,
                  terminal: snap.terminal,
                }
              : prev,
          );
          if (snap.terminal) {
            void handleTerminalFetch(snap);
          }
        } catch {
          // Ignore malformed event line
        }
      });

      es.onerror = () => {
        closeActiveEventSource();
        void (async () => {
          try {
            const polled = await apiClient.getGenerationJob(created.id);
            setGenJob(polled);
            if (polled.status === "succeeded") {
              setGenVariants(polled.variants || []);
              setGenStatusText(
                `Generated ${polled.variants.length} editable draft variants.`,
              );
              setGenError(null);
            } else if (polled.terminal) {
              setGenError(polled.error || `Generation ${polled.status}.`);
              setGenStatusText(`Generation ${polled.status}.`);
            } else {
              setGenError("Live status stream disconnected. Retry or edit manually.");
              setGenStatusText("Status stream interrupted.");
            }
          } catch {
            setGenError("Live status stream disconnected. Retry or edit manually.");
            setGenStatusText("Status stream interrupted.");
          } finally {
            setGenBusy(false);
          }
        })();
      };
    } catch (err) {
      closeActiveEventSource();
      const msg =
        err instanceof ApiError
          ? err.friendlyMessage
          : "Failed to start draft generation.";
      setGenError(msg);
      setGenStatusText("Generation could not start.");
      setGenBusy(false);
      onNotify("err", msg);
    }
  };

  const handleApplyVariant = async (idx: number, variant: GenerationVariant) => {
    setSubject(variant.subject);
    setSalutation(variant.salutation);
    setBodyText(variant.paragraphs.join("\n\n"));
    setClosing(variant.closing);

    if (genJob && (activeDraftId || targetId)) {
      try {
        const res = await apiClient.applyGenerationVariant(genJob.id, {
          variant_index: idx,
          card_draft_id: activeDraftId || undefined,
          person_id: !activeDraftId && targetKind === "person" ? targetId || undefined : undefined,
          household_id:
            !activeDraftId && targetKind === "household" ? targetId || undefined : undefined,
          signer_group_id: signerGroupId || undefined,
          template: templateId,
        });
        setActiveDraftId(res.draft.id);
        setDrafts((prev) =>
          prev.some((d) => d.id === res.draft.id)
            ? prev.map((d) => (d.id === res.draft.id ? res.draft : d))
            : [res.draft, ...prev],
        );
        onNotify(
          "ok",
          `Inserted "${variant.label}" into editable draft. Review and edit before sending.`,
        );
      } catch (err) {
        onNotify(
          "warn",
          err instanceof ApiError
            ? `Inserted "${variant.label}" into editor (save manually: ${err.friendlyMessage})`
            : `Inserted "${variant.label}" into editor. Review and save before sending.`,
        );
      }
    } else {
      onNotify(
        "ok",
        `Inserted "${variant.label}" into editor. Review and save before sending.`,
      );
    }

    subjectInputRef.current?.focus();
  };

  const defaultEmailsForTarget = useCallback(
    (kind: "person" | "household", id: string): { emails: string[]; salutationName: string } => {
      if (!id) {
        return { emails: [], salutationName: "" };
      }
      if (kind === "person") {
        const p = people.find((x) => x.id === id);
        if (!p) {
          return { emails: [], salutationName: "" };
        }
        const primary = getPrimaryEmail(p);
        return {
          emails: primary ? [primary] : [],
          salutationName: p.salutation_name || p.name.split(/\s+/)[0] || p.name,
        };
      }
      const hh = households.find((x) => x.id === id);
      if (!hh) {
        return { emails: [], salutationName: "" };
      }
      const memberSet = new Set(hh.member_ids);
      const emails: string[] = [];
      for (const p of people) {
        if (memberSet.has(p.id)) {
          const em = getPrimaryEmail(p);
          if (em && !emails.includes(em)) {
            emails.push(em);
          }
        }
      }
      return { emails, salutationName: hh.salutation_name || hh.name };
    },
    [people, households],
  );

  const loadComposerData = useCallback(async () => {
    setLoading(true);
    try {
      const [draftList, jobList] = await Promise.all([
        apiClient.listDrafts(),
        apiClient.listScheduledJobs(),
      ]);
      setDrafts(draftList);
      setScheduledJobs(jobList);
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to load drafts and schedule.",
      );
    } finally {
      setLoading(false);
    }
  }, [onNotify]);

  useEffect(() => {
    void loadComposerData();
  }, [loadComposerData]);

  const applyDraftToForm = useCallback((d: CardDraft) => {
    setActiveDraftId(d.id);
    setCampaignItemId(d.campaign_item_id);
    if (d.household_id) {
      setTargetKind("household");
      setTargetId(d.household_id);
    } else {
      setTargetKind("person");
      setTargetId(d.person_id || "");
    }
    setSignerGroupId(d.signer_group_id || "");
    setPhotoMediaAssetId(d.photo_media_asset_id || "");
    setPhotoLayout((d.photo_layout as PhotoLayout) || "none");
    setPhotoCaption(d.photo_caption || "");
    setOccasionType(d.occasion_type || "personal");
    setTemplateId(d.template || "holiday-classic");
    setFooterStyle(d.footer_style || "personal");
    setIncludeSignature(Boolean(d.include_signature_image));
    setToAddrsText(d.to_addrs.join(", "));
    setSubject(d.subject);
    setTitle(d.title);
    setSubtitle(d.subtitle);
    setSalutation(d.salutation);
    setBodyText(d.paragraphs.join("\n\n"));
    setClosing(d.closing || "Warmly,");
  }, []);

  const defaultSignerGroup = useMemo(
    () => signerGroups.find((g) => g.is_default) || null,
    [signerGroups],
  );

  const photoAssets = useMemo(
    () => mediaAssets.filter((a) => a.asset_kind === "photo"),
    [mediaAssets],
  );

  const startFreshAdHocDraft = useCallback(
    (opts?: {
      kind?: "person" | "household";
      id?: string;
      campaignItemId?: string | null;
      occasion?: string;
      template?: string;
      noteIdea?: string;
    }) => {
      const kind = opts?.kind || "person";
      const id = opts?.id || (kind === "person" ? people[0]?.id || "" : households[0]?.id || "");
      const { emails, salutationName } = defaultEmailsForTarget(kind, id);
      const chosenTemplateId =
        opts?.template || config?.templates?.[0]?.id || "holiday-classic";
      const tmpl = config?.templates?.find((t) => t.id === chosenTemplateId);

      setActiveDraftId(null);
      setCampaignItemId(opts?.campaignItemId ?? null);
      setTargetKind(kind);
      setTargetId(id);
      setSignerGroupId(defaultSignerGroup?.id || "");
      setPhotoMediaAssetId("");
      setPhotoLayout("none");
      setPhotoCaption("");
      setOccasionType(opts?.occasion || "personal");
      setTemplateId(chosenTemplateId);
      setFooterStyle(defaultSignerGroup?.footer_style || config?.default_footer || "personal");
      setIncludeSignature(true);
      setToAddrsText(emails.join(", "));
      setSubject(tmpl?.default_subject || "Warm regards");
      setTitle(tmpl?.default_title || "Warm Regards");
      setSubtitle(tmpl?.default_subtitle || "");
      setSalutation(salutationName ? `Dear ${salutationName},` : "Hello,");
      setBodyText(opts?.noteIdea || "Hope this note finds you well.");
      setClosing(defaultSignerGroup?.closing_default || tmpl?.default_closing || "Warmly,");
    },
    [config, people, households, defaultSignerGroup, defaultEmailsForTarget],
  );

  // React to launchContext from People / Households / Today / Campaigns
  useEffect(() => {
    if (!launchContext) {
      return;
    }
    if (launchContext.householdId) {
      startFreshAdHocDraft({
        kind: "household",
        id: launchContext.householdId,
        campaignItemId: launchContext.campaignItemId ?? null,
        occasion: launchContext.occasionType,
        template: launchContext.template,
        noteIdea: launchContext.noteIdea,
      });
    } else if (launchContext.personId) {
      startFreshAdHocDraft({
        kind: "person",
        id: launchContext.personId,
        campaignItemId: launchContext.campaignItemId ?? null,
        occasion: launchContext.occasionType,
        template: launchContext.template,
        noteIdea: launchContext.noteIdea,
      });
    }
  }, [launchContext?.nonce]);

  const handleTargetChange = (nextKind: "person" | "household", nextId: string) => {
    setTargetKind(nextKind);
    setTargetId(nextId);
    if (!activeDraftId && nextId) {
      const { emails, salutationName } = defaultEmailsForTarget(nextKind, nextId);
      setToAddrsText(emails.join(", "));
      if (salutationName) {
        setSalutation(`Dear ${salutationName},`);
      }
    }
  };

  const buildNotePayload = useCallback(
    () => ({
      template: templateId,
      signer_group_id: signerGroupId || null,
      photo_media_asset_id: photoMediaAssetId || null,
      photo_layout: photoMediaAssetId ? photoLayout : ("none" as PhotoLayout),
      photo_caption: photoCaption,
      subject: subject || "Warm regards",
      title: title || "Warm Regards",
      subtitle,
      salutation,
      paragraphs: parseParagraphs(bodyText),
      closing,
      include_signature_image: includeSignature,
      footer_style: footerStyle,
    }),
    [
      templateId,
      signerGroupId,
      photoMediaAssetId,
      photoLayout,
      photoCaption,
      subject,
      title,
      subtitle,
      salutation,
      bodyText,
      closing,
      includeSignature,
      footerStyle,
    ],
  );

  const refreshPreview = useCallback(async () => {
    previewAbortRef.current?.abort();
    const controller = new AbortController();
    previewAbortRef.current = controller;
    setPreviewLoading(true);
    setPreviewError(null);
    try {
      const res = await apiClient.previewCard(
        {
          note: buildNotePayload(),
          signer_group_id: signerGroupId || undefined,
          photo_media_asset_id: photoMediaAssetId || undefined,
          photo_layout: photoMediaAssetId ? photoLayout : "none",
          photo_caption: photoCaption,
          from_email: config?.from_email || undefined,
        },
        controller.signal,
      );
      setPreviewHtml(res.html);
      setPreviewText(res.text);
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") {
        return;
      }
      setPreviewError(
        err instanceof ApiError ? err.friendlyMessage : "Preview generation failed.",
      );
    } finally {
      setPreviewLoading(false);
    }
  }, [
    buildNotePayload,
    signerGroupId,
    photoMediaAssetId,
    photoLayout,
    photoCaption,
    config?.from_email,
  ]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      void refreshPreview();
    }, 200);
    return () => window.clearTimeout(timer);
  }, [refreshPreview]);

  const handleSaveDraft = async (): Promise<CardDraft | null> => {
    if (!targetId) {
      onNotify("err", "Select a person or household target before saving a draft.");
      return null;
    }
    setSaving(true);
    try {
      const payload = {
        campaign_item_id: campaignItemId,
        person_id: targetKind === "person" ? targetId : null,
        household_id: targetKind === "household" ? targetId : null,
        signer_group_id: signerGroupId || null,
        photo_media_asset_id: photoMediaAssetId || null,
        photo_layout: photoMediaAssetId ? photoLayout : ("none" as PhotoLayout),
        photo_caption: photoCaption,
        occasion_type: occasionType,
        template: templateId,
        to_addrs: parseToAddrsText(toAddrsText),
        subject,
        title,
        subtitle,
        salutation,
        paragraphs: parseParagraphs(bodyText),
        closing,
        include_signature_image: includeSignature,
        footer_style: footerStyle,
      };
      let saved: CardDraft;
      if (activeDraftId) {
        saved = await apiClient.updateDraft(activeDraftId, payload);
        setDrafts((prev) => prev.map((d) => (d.id === saved.id ? saved : d)));
        onNotify("ok", `Updated draft "${saved.subject || saved.id}".`);
      } else {
        saved = await apiClient.createDraft(payload);
        setActiveDraftId(saved.id);
        setDrafts((prev) => [saved, ...prev]);
        onNotify(
          "ok",
          saved.campaign_item_id
            ? `Saved campaign draft "${saved.subject || saved.id}".`
            : `Saved standalone ad-hoc draft "${saved.subject || saved.id}".`,
        );
      }
      return saved;
    } catch (err) {
      onNotify("err", err instanceof ApiError ? err.friendlyMessage : "Failed to save draft.");
      return null;
    } finally {
      setSaving(false);
    }
  };

  const handleDeleteDraft = async (draftId: string) => {
    setSaving(true);
    try {
      await apiClient.deleteDraft(draftId);
      setDrafts((prev) => prev.filter((d) => d.id !== draftId));
      if (activeDraftId === draftId) {
        startFreshAdHocDraft();
      }
      onNotify("ok", "Deleted card draft.");
    } catch (err) {
      onNotify("err", err instanceof ApiError ? err.friendlyMessage : "Failed to delete draft.");
    } finally {
      setSaving(false);
    }
  };

  const handleSendNow = async (opts: { mode: "live" | "test"; bcc: string }) => {
    setDeliveryBusy(true);
    try {
      let saved: CardDraft | null = null;
      if (targetId || opts.mode === "live") {
        saved = await handleSaveDraft();
        if (!saved) {
          return;
        }
      }
      const recipients = parseToAddrsText(toAddrsText);
      const res = await apiClient.sendEmail({
        draft_id: saved?.id || activeDraftId || undefined,
        person_id: targetKind === "person" ? targetId || undefined : undefined,
        household_id: targetKind === "household" ? targetId || undefined : undefined,
        signer_group_id: signerGroupId || undefined,
        photo_media_asset_id: photoMediaAssetId || undefined,
        photo_layout: photoMediaAssetId ? photoLayout : "none",
        photo_caption: photoCaption,
        mode: opts.mode,
        to_addrs: opts.mode === "live" ? recipients : undefined,
        bcc: opts.bcc.trim() || undefined,
        note: buildNotePayload(),
      });
      setDialogOpen(false);
      await Promise.all([loadComposerData(), onActivityChanged()]);
      onNotify(
        "ok",
        opts.mode === "test"
          ? `Sent test card to ${res.sent_message.to_addr}.`
          : `Sent card to ${res.sent_message.to_addr} and recorded timeline interaction.`,
      );
    } catch (err) {
      onNotify("err", err instanceof ApiError ? err.friendlyMessage : "Failed to send card.");
    } finally {
      setDeliveryBusy(false);
    }
  };

  const handleScheduleSend = async (opts: {
    mode: "live" | "test";
    sendAtIso: string;
    bcc: string;
  }) => {
    setDeliveryBusy(true);
    try {
      let saved: CardDraft | null = null;
      if (targetId || opts.mode === "live") {
        saved = await handleSaveDraft();
        if (!saved) {
          return;
        }
      }
      const recipients = parseToAddrsText(toAddrsText);
      const job = await apiClient.createScheduledJob({
        draft_id: saved?.id || activeDraftId || undefined,
        person_id: targetKind === "person" ? targetId || undefined : undefined,
        household_id: targetKind === "household" ? targetId || undefined : undefined,
        signer_group_id: signerGroupId || undefined,
        photo_media_asset_id: photoMediaAssetId || undefined,
        photo_layout: photoMediaAssetId ? photoLayout : "none",
        photo_caption: photoCaption,
        mode: opts.mode,
        send_at: opts.sendAtIso,
        to_addrs: opts.mode === "live" ? recipients : undefined,
        bcc: opts.bcc.trim() || undefined,
        note: buildNotePayload(),
      });
      setDialogOpen(false);
      setScheduledJobs((prev) => [job, ...prev]);
      await onActivityChanged();
      onNotify("ok", `Scheduled card to ${job.to_addr} for ${job.send_at || opts.sendAtIso}.`);
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to schedule card.",
      );
    } finally {
      setDeliveryBusy(false);
    }
  };

  const handleCancelJob = async (jobId: string) => {
    try {
      const updated = await apiClient.cancelScheduledJob(jobId);
      setScheduledJobs((prev) => prev.map((j) => (j.id === updated.id ? updated : j)));
      onNotify("ok", "Cancelled scheduled delivery.");
    } catch (err) {
      onNotify(
        "err",
        err instanceof ApiError ? err.friendlyMessage : "Failed to cancel scheduled job.",
      );
    }
  };

  const filteredDrafts = useMemo(() => {
    if (draftFilter === "ad_hoc") {
      return drafts.filter((d) => d.campaign_item_id === null);
    }
    if (draftFilter === "campaign") {
      return drafts.filter((d) => d.campaign_item_id !== null);
    }
    return drafts;
  }, [drafts, draftFilter]);

  const staleJobs = useMemo(
    () => scheduledJobs.filter((j) => j.status === "stale_review_required"),
    [scheduledJobs],
  );

  const personOptions = useMemo(() => {
    const base = people.slice(0, 300);
    if (targetKind === "person" && targetId && !base.some((p) => p.id === targetId)) {
      const selected = people.find((p) => p.id === targetId);
      if (selected) {
        return [selected, ...base];
      }
    }
    return base;
  }, [people, targetKind, targetId]);

  const recipientsList = parseToAddrsText(toAddrsText);
  const llmCount = enabledLlmBackends.length;

  return (
    <section aria-label="Card composer and sandboxed preview">
      {staleJobs.length > 0 ? (
        <div id="staleReviewWarning" className="stale-warning" role="alert">
          <strong>Manual review required ({staleJobs.length} stale job(s)):</strong> One or more
          scheduled deliveries entered <code>stale_review_required</code> after an interrupted
          sending state. Check your Sent folder before re-sending so recipients do not receive
          duplicates.
        </div>
      ) : null}

      <div className="composer-layout">
        <div>
          <div className="card">
            <div className="section-head">
              <div>
                <h2 className="section-title">
                  {activeDraftId ? "Edit Card Draft" : "Compose Card"}
                </h2>
                <p className="muted">
                  {campaignItemId ? (
                    <span className="pill pill-info">Campaign draft</span>
                  ) : (
                    <span className="pill pill-ok" id="adHocBadge">
                      Ad-hoc standalone draft
                    </span>
                  )}
                </p>
              </div>
              <div className="btn-row">
                <button
                  type="button"
                  id="newAdHocDraftBtn"
                  className="btn btn-sm"
                  onClick={() => startFreshAdHocDraft({ campaignItemId: null })}
                >
                  + New Ad-hoc Draft
                </button>
                <button
                  type="button"
                  id="saveDraftBtn"
                  className="btn btn-primary btn-sm"
                  disabled={saving}
                  onClick={() => void handleSaveDraft()}
                >
                  {saving ? "Saving..." : "Save Draft"}
                </button>
                <button
                  type="button"
                  id="openSocialShareDrawerBtn"
                  className="btn btn-sm"
                  onClick={() => setSocialDrawerOpen(true)}
                >
                  Share &amp; Social
                </button>
                <button
                  type="button"
                  id="openScheduleDialogBtn"
                  className="btn btn-sm"
                  onClick={() => {
                    setDialogAction("schedule");
                    setDialogOpen(true);
                  }}
                >
                  Schedule
                </button>
                <button
                  type="button"
                  id="openSendDialogBtn"
                  className="btn btn-primary btn-sm"
                  onClick={() => {
                    setDialogAction("send");
                    setDialogOpen(true);
                  }}
                >
                  Send
                </button>
              </div>
            </div>

            {/* LLM Generation panel: 0 / 1 / >1 backend selector states (R-14, R-16, R-17) */}
            {llmCount === 0 ? (
              <div
                id="llmDisabledPlaceholder"
                className="llm-disabled-box"
                style={{ marginBottom: "0.85rem" }}
              >
                <div>
                  <strong>AI Draft Generation unavailable</strong>
                  <p className="muted">
                    Zero LLM backends are configured for this workspace. Compose manually below or
                    configure an LLM backend in Settings.
                  </p>
                </div>
                <div className="btn-row">
                  <button
                    type="button"
                    id="llmGenerateDisabledBtn"
                    className="btn btn-sm"
                    disabled
                    aria-disabled="true"
                  >
                    Generate Draft (Disabled)
                  </button>
                  <button
                    type="button"
                    id="llmGoToSettingsBtn"
                    className="btn btn-sm"
                    onClick={onOpenSettings}
                  >
                    Open Settings
                  </button>
                </div>
              </div>
            ) : (
              <div id="llmGeneratorPanel" className="llm-panel">
                <div className="section-head" style={{ marginBottom: "0.5rem" }}>
                  <div>
                    <h3 className="section-title" style={{ fontSize: "0.96rem" }}>
                      AI Draft Assistant
                    </h3>
                    {llmCount === 1 ? (
                      <p className="muted" id="llmSingleBackendBadge">
                        Using <strong>{enabledLlmBackends[0].name}</strong> (
                        <code>{enabledLlmBackends[0].driver_type}</code>
                        {enabledLlmBackends[0].model ? ` / ${enabledLlmBackends[0].model}` : ""})
                      </p>
                    ) : null}
                  </div>
                  <button
                    type="button"
                    id="llmOpenSettingsLinkBtn"
                    className="btn btn-sm"
                    onClick={onOpenSettings}
                  >
                    Manage Backends
                  </button>
                </div>

                <div className="llm-notice" id="llmComposerNotice">
                  <strong>Notice:</strong> Prompt context sent to an external HTTPS LLM API or
                  cloud-backed CLI leaves your server for that provider. Generated variants only
                  populate this editable draft and never auto-send.
                </div>

                {llmCount > 1 ? (
                  <div className="field" style={{ marginBottom: "0.65rem", maxWidth: "420px" }}>
                    <label htmlFor="composerLlmBackendSelect">LLM Backend</label>
                    <select
                      id="composerLlmBackendSelect"
                      value={selectedBackendId}
                      disabled={genBusy}
                      onChange={(e) => setSelectedBackendId(e.target.value)}
                    >
                      {enabledLlmBackends.map((b) => (
                        <option key={b.id} value={b.id}>
                          {b.name} — {b.driver_type}
                          {b.model ? ` (${b.model})` : ""}
                          {b.is_default ? " [Default]" : ""}
                        </option>
                      ))}
                    </select>
                  </div>
                ) : null}

                <div className="form-grid" style={{ marginBottom: "0.6rem" }}>
                  <div className="field">
                    <label htmlFor="llmApprovedContextInput">
                      Approved facts (safe to mention in card)
                    </label>
                    <textarea
                      id="llmApprovedContextInput"
                      rows={2}
                      value={approvedContext}
                      onChange={(e) => setApprovedContext(e.target.value)}
                      placeholder="Shared hike last fall, congrats on new studio..."
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="llmPrivateContextInput">
                      Private tone context (non-disclosable — never quoted)
                    </label>
                    <textarea
                      id="llmPrivateContextInput"
                      rows={2}
                      value={privateContext}
                      onChange={(e) => setPrivateContext(e.target.value)}
                      placeholder="Keep tone gentle and unhurried; avoid mentioning..."
                    />
                  </div>
                </div>

                <div className="field" style={{ marginBottom: "0.6rem" }}>
                  <label htmlFor="llmUserGuidanceInput">Optional guidance</label>
                  <input
                    id="llmUserGuidanceInput"
                    value={userGuidance}
                    onChange={(e) => setUserGuidance(e.target.value)}
                    placeholder="Two short paragraphs, warm and sincere"
                  />
                </div>

                <div
                  className="btn-row"
                  style={{ justifyContent: "space-between", alignItems: "center", flexWrap: "wrap" }}
                >
                  <div>
                    <label className="field-inline">
                      <input
                        id="llmIncludeWritingStyleCheckbox"
                        type="checkbox"
                        checked={includeWritingStyle}
                        onChange={(e) => setIncludeWritingStyle(e.target.checked)}
                      />
                      Apply workspace writing-style profile &amp; signer-group override
                    </label>
                    <div className="muted" id="llmActiveStyleSummary" style={{ marginTop: "0.2rem" }}>
                      {activeSignerGroup ? (
                        <>
                          Voice:{" "}
                          <strong>
                            {activeSignerGroup.members.length +
                              activeSignerGroup.non_signing_names.length >=
                            2
                              ? 'Plural ("We")'
                              : 'Singular ("I")'}
                          </strong>{" "}
                          ({activeSignerGroup.name}
                          {activeSignerGroup.style_notes_md.trim()
                            ? " · style override active"
                            : ""}
                          )
                        </>
                      ) : (
                        <>Voice: Singular (&quot;I&quot;) workspace default</>
                      )}
                    </div>
                  </div>
                  <button
                    type="button"
                    id="llmGenerateBtn"
                    className="btn btn-primary btn-sm"
                    disabled={genBusy}
                    onClick={() => void handleStartGeneration()}
                  >
                    {genBusy ? "Generating..." : "Generate Draft Variants"}
                  </button>
                </div>

                {/* Live SSE progress panel */}
                {genBusy || genStatusText || genError ? (
                  <div
                    id="llmJobProgressPanel"
                    className="llm-progress-box"
                    aria-live="polite"
                    role="status"
                  >
                    <div className="btn-row" style={{ justifyContent: "space-between" }}>
                      <span>
                        <strong>{genStatusText || "Working..."}</strong>
                        {genJob ? (
                          <span className="pill pill-info" style={{ marginLeft: "0.45rem" }}>
                            {genJob.status}
                          </span>
                        ) : null}
                      </span>
                    </div>
                    {genError ? (
                      <div className="error-state" role="alert" style={{ marginTop: "0.55rem", textAlign: "left" }}>
                        <p style={{ marginBottom: "0.5rem" }}>{genError}</p>
                        <div className="btn-row">
                          <button
                            type="button"
                            id="llmRetryBtn"
                            className="btn btn-sm btn-primary"
                            disabled={genBusy}
                            onClick={() => void handleStartGeneration()}
                          >
                            Retry Generation
                          </button>
                          <button
                            type="button"
                            id="llmManualFallbackBtn"
                            className="btn btn-sm"
                            onClick={() => {
                              setGenError(null);
                              bodyInputRef.current?.focus();
                            }}
                          >
                            Continue Editing Manually
                          </button>
                        </div>
                      </div>
                    ) : null}
                  </div>
                ) : null}

                {/* Side-by-side 2-to-3 variant picker (strictly escaped React text) */}
                {genVariants.length > 0 ? (
                  <div id="llmVariantPicker" aria-label="Generated draft variants">
                    <div className="variant-grid">
                      {genVariants.map((variant, idx) => (
                        <article
                          key={`${variant.label}-${idx}`}
                          className="variant-card"
                          data-variant-index={idx}
                        >
                          <div>
                            <div className="section-head" style={{ marginBottom: "0.35rem" }}>
                              <strong>{variant.label}</strong>
                              <span className="variant-card-meta">Option {idx + 1}</span>
                            </div>
                            <div className="variant-card-meta" style={{ marginBottom: "0.35rem" }}>
                              Subject: {variant.subject}
                            </div>
                            <div className="variant-card-body">
                              <p style={{ marginBottom: "0.35rem" }}>{variant.salutation}</p>
                              {variant.paragraphs.map((para, pIdx) => (
                                <p key={pIdx} style={{ marginBottom: "0.35rem" }}>
                                  {para}
                                </p>
                              ))}
                              <p>{variant.closing}</p>
                            </div>
                          </div>
                          <button
                            type="button"
                            id={`useVariantBtn-${idx}`}
                            className="btn btn-primary btn-sm use-variant-btn"
                            onClick={() => void handleApplyVariant(idx, variant)}
                          >
                            Insert into Editable Draft
                          </button>
                        </article>
                      ))}
                    </div>
                  </div>
                ) : null}
              </div>
            )}

            <div className="form-grid" style={{ marginBottom: "0.75rem" }}>
              <div className="field">
                <label htmlFor="draftTargetKindSelect">Recipient target type</label>
                <select
                  id="draftTargetKindSelect"
                  value={targetKind}
                  disabled={campaignItemId !== null}
                  onChange={(e) =>
                    handleTargetChange(e.target.value as "person" | "household", "")
                  }
                >
                  <option value="person">Individual Person</option>
                  <option value="household">Household</option>
                </select>
              </div>
              <div className="field">
                <label htmlFor="draftTargetIdSelect">Recipient</label>
                <select
                  id="draftTargetIdSelect"
                  value={targetId}
                  disabled={campaignItemId !== null}
                  onChange={(e) => handleTargetChange(targetKind, e.target.value)}
                >
                  <option value="">Select {targetKind}...</option>
                  {targetKind === "person"
                    ? personOptions.map((p) => (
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
                <label htmlFor="draftOccasionSelect">Occasion</label>
                <select
                  id="draftOccasionSelect"
                  value={occasionType}
                  onChange={(e) => setOccasionType(e.target.value)}
                >
                  <option value="personal">Personal</option>
                  <option value="holiday">Holiday</option>
                  <option value="birthday">Birthday</option>
                  <option value="anniversary">Anniversary</option>
                  <option value="thanks">Thanks</option>
                  <option value="follow_up">Follow-up</option>
                </select>
              </div>
              <div className="field">
                <label htmlFor="draftTemplateSelect">Card template</label>
                <select
                  id="draftTemplateSelect"
                  value={templateId}
                  onChange={(e) => setTemplateId(e.target.value)}
                >
                  {(config?.templates || []).length > 0 ? (
                    config!.templates.map((t) => (
                      <option key={t.id} value={t.id}>
                        {t.name}
                      </option>
                    ))
                  ) : (
                    <option value="holiday-classic">Holiday Classic</option>
                  )}
                </select>
              </div>
            </div>

            <div className="field" style={{ marginBottom: "0.7rem" }}>
              <label htmlFor="draftToAddrsInput">
                Recipient email addresses (comma-separated, editable snapshot)
              </label>
              <input
                id="draftToAddrsInput"
                value={toAddrsText}
                onChange={(e) => setToAddrsText(e.target.value)}
                placeholder="recipient@example.com, partner@example.com"
              />
            </div>

            <div className="form-grid" style={{ marginBottom: "0.7rem" }}>
              <div className="field">
                <label htmlFor="draftSubjectInput">Email subject</label>
                <input
                  ref={subjectInputRef}
                  id="draftSubjectInput"
                  value={subject}
                  onChange={(e) => setSubject(e.target.value)}
                  placeholder="Warm wishes for the season"
                />
              </div>
              <div className="field">
                <label htmlFor="draftTitleInput">Card title</label>
                <input
                  id="draftTitleInput"
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                  placeholder="Warm Regards"
                />
              </div>
              <div className="field">
                <label htmlFor="draftSubtitleInput">Card subtitle</label>
                <input
                  id="draftSubtitleInput"
                  value={subtitle}
                  onChange={(e) => setSubtitle(e.target.value)}
                />
              </div>
              <div className="field">
                <label htmlFor="draftSalutationInput">Salutation</label>
                <input
                  id="draftSalutationInput"
                  value={salutation}
                  onChange={(e) => setSalutation(e.target.value)}
                  placeholder="Dear Elena,"
                />
              </div>
            </div>

            <div className="field" style={{ marginBottom: "0.7rem" }}>
              <label htmlFor="draftBodyInput">
                Card message paragraphs (separate paragraphs with a blank line)
              </label>
              <textarea
                ref={bodyInputRef}
                id="draftBodyInput"
                rows={6}
                value={bodyText}
                onChange={(e) => setBodyText(e.target.value)}
              />
            </div>

            {/* Signer group & Photo card controls */}
            <div className="card-section" style={{ marginBottom: "0.75rem" }}>
              <div className="section-head" style={{ marginBottom: "0.5rem" }}>
                <span className="muted" style={{ fontWeight: 600 }}>
                  Co-Signers &amp; Photo Card Layout
                </span>
                <button
                  type="button"
                  id="composerManageSignersMediaBtn"
                  className="btn btn-sm"
                  onClick={onOpenSignersMedia}
                >
                  Manage Signers &amp; Media
                </button>
              </div>
              <div className="form-grid" style={{ marginBottom: "0.65rem" }}>
                <div className="field">
                  <label htmlFor="draftSignerGroupSelect">Signer group</label>
                  <select
                    id="draftSignerGroupSelect"
                    value={signerGroupId}
                    onChange={(e) => {
                      const nextId = e.target.value;
                      setSignerGroupId(nextId);
                      const chosen = signerGroups.find((g) => g.id === nextId);
                      if (chosen) {
                        if (chosen.closing_default) {
                          setClosing(chosen.closing_default);
                        }
                        if (chosen.footer_style) {
                          setFooterStyle(chosen.footer_style);
                        }
                      }
                    }}
                  >
                    <option value="">Workspace default sender</option>
                    {signerGroups.map((g) => (
                      <option key={g.id} value={g.id}>
                        {g.name} ({g.members.length} signer{g.members.length === 1 ? "" : "s"})
                      </option>
                    ))}
                  </select>
                </div>
                <div className="field">
                  <label htmlFor="draftPhotoAssetSelect">Card photo</label>
                  <select
                    id="draftPhotoAssetSelect"
                    value={photoMediaAssetId}
                    onChange={(e) => {
                      const nextPhotoId = e.target.value;
                      setPhotoMediaAssetId(nextPhotoId);
                      if (!nextPhotoId) {
                        setPhotoLayout("none");
                      } else if (photoLayout === "none") {
                        setPhotoLayout("top_banner");
                      }
                      const chosen = photoAssets.find((a) => a.id === nextPhotoId);
                      if (chosen && chosen.caption && !photoCaption.trim()) {
                        setPhotoCaption(chosen.caption);
                      }
                    }}
                  >
                    <option value="">No photo</option>
                    {photoAssets.map((a) => (
                      <option key={a.id} value={a.id}>
                        {a.original_filename || a.id} ({a.width || "?"}x{a.height || "?"})
                      </option>
                    ))}
                  </select>
                </div>
                <div className="field">
                  <label htmlFor="draftPhotoLayoutSelect">Photo layout</label>
                  <select
                    id="draftPhotoLayoutSelect"
                    value={photoLayout}
                    disabled={!photoMediaAssetId}
                    onChange={(e) => setPhotoLayout(e.target.value as PhotoLayout)}
                  >
                    <option value="none">None</option>
                    <option value="top_banner">Top banner</option>
                    <option value="framed_inset">Framed inset (above salutation)</option>
                    <option value="bottom_keepsake">Bottom keepsake (with caption)</option>
                  </select>
                </div>
                <div className="field">
                  <label htmlFor="draftPhotoCaptionInput">Photo caption</label>
                  <input
                    id="draftPhotoCaptionInput"
                    value={photoCaption}
                    disabled={!photoMediaAssetId}
                    onChange={(e) => setPhotoCaption(e.target.value)}
                    placeholder="Autumn afternoon by the lake"
                  />
                </div>
              </div>
            </div>

            <div className="form-grid">
              <div className="field">
                <label htmlFor="draftClosingInput">Closing</label>
                <input
                  id="draftClosingInput"
                  value={closing}
                  onChange={(e) => setClosing(e.target.value)}
                />
              </div>
              <div className="field">
                <label htmlFor="draftFooterStyleSelect">Footer style</label>
                <select
                  id="draftFooterStyleSelect"
                  value={footerStyle}
                  onChange={(e) => setFooterStyle(e.target.value)}
                >
                  <option value="personal">personal</option>
                  <option value="professional">professional</option>
                  <option value="none">none</option>
                </select>
              </div>
              <div className="field" style={{ justifyContent: "flex-end" }}>
                <label className="field-inline">
                  <input
                    id="draftIncludeSigCheckbox"
                    type="checkbox"
                    checked={includeSignature}
                    onChange={(e) => setIncludeSignature(e.target.checked)}
                  />
                  Include signature image
                </label>
              </div>
            </div>
          </div>

          {/* Saved Drafts List */}
          <div className="card">
            <div className="section-head">
              <h3 className="section-title">Saved Drafts ({filteredDrafts.length})</h3>
              <div className="btn-row">
                {(["all", "ad_hoc", "campaign"] as const).map((f) => (
                  <button
                    key={f}
                    type="button"
                    className={`btn btn-sm ${draftFilter === f ? "btn-primary" : ""}`}
                    onClick={() => setDraftFilter(f)}
                  >
                    {f === "all" ? "All" : f === "ad_hoc" ? "Ad-hoc" : "Campaign"}
                  </button>
                ))}
              </div>
            </div>
            {loading && drafts.length === 0 ? (
              <div className="loading-state" role="status">
                Loading drafts...
              </div>
            ) : filteredDrafts.length === 0 ? (
              <div className="empty-state">No saved drafts yet.</div>
            ) : (
              <table className="data-table" id="savedDraftsTable">
                <thead>
                  <tr>
                    <th>Subject / Title</th>
                    <th>Kind</th>
                    <th>Recipients</th>
                    <th>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredDrafts.map((d) => (
                    <tr key={d.id} data-draft-id={d.id}>
                      <td>
                        <strong>{d.subject || d.title || "(untitled)"}</strong>
                      </td>
                      <td>
                        {d.campaign_item_id ? (
                          <span className="pill pill-info">Campaign</span>
                        ) : (
                          <span className="pill pill-ok">Ad-hoc</span>
                        )}
                      </td>
                      <td>{d.to_addrs.join(", ") || "-"}</td>
                      <td className="btn-row">
                        <button
                          type="button"
                          className="btn btn-sm"
                          onClick={() => applyDraftToForm(d)}
                        >
                          Open
                        </button>
                        <button
                          type="button"
                          className="btn btn-danger btn-sm"
                          onClick={() => void handleDeleteDraft(d.id)}
                        >
                          Delete
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>

          {/* Scheduled Jobs Queue */}
          <div className="card">
            <div className="section-head">
              <h3 className="section-title">Scheduled Deliveries ({scheduledJobs.length})</h3>
              <button
                type="button"
                className="btn btn-sm"
                onClick={() => void loadComposerData()}
              >
                Refresh
              </button>
            </div>
            {scheduledJobs.length === 0 ? (
              <div className="empty-state">No scheduled deliveries in queue.</div>
            ) : (
              <table className="data-table" id="scheduledJobsTable">
                <thead>
                  <tr>
                    <th>Recipient</th>
                    <th>Subject</th>
                    <th>Send At</th>
                    <th>Status</th>
                    <th>Action</th>
                  </tr>
                </thead>
                <tbody>
                  {scheduledJobs.map((job) => (
                    <tr key={job.id} data-scheduled-job-id={job.id}>
                      <td>{job.to_addr}</td>
                      <td>{job.subject}</td>
                      <td>{job.send_at ? job.send_at.slice(0, 16).replace("T", " ") : "-"}</td>
                      <td>
                        <span
                          className={`pill ${
                            job.status === "sent"
                              ? "pill-ok"
                              : job.status === "stale_review_required"
                                ? "pill-warn"
                                : job.status === "failed"
                                  ? "pill-err"
                                  : "pill-info"
                          }`}
                        >
                          {job.status}
                        </span>
                        {job.error ? <div className="muted">{job.error}</div> : null}
                      </td>
                      <td>
                        {job.status === "scheduled" ? (
                          <button
                            type="button"
                            className="btn btn-danger btn-sm cancel-scheduled-btn"
                            onClick={() => void handleCancelJob(job.id)}
                          >
                            Cancel
                          </button>
                        ) : (
                          <span className="muted">-</span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </div>

        <SandboxedPreview
          html={previewHtml}
          text={previewText}
          mode={previewMode}
          onModeChange={setPreviewMode}
          loading={previewLoading}
          error={previewError}
        />
      </div>

      <ScheduleSendDialog
        open={dialogOpen}
        initialAction={dialogAction}
        recipients={recipientsList}
        subject={subject}
        defaultBcc={config?.default_bcc_email || ""}
        fromEmail={config?.from_email || ""}
        smtpConfigured={Boolean(config?.smtp_configured)}
        busy={deliveryBusy}
        onClose={() => setDialogOpen(false)}
        onSendNow={handleSendNow}
        onSchedule={handleScheduleSend}
      />

      <SocialShareDrawer
        open={socialDrawerOpen}
        draftId={activeDraftId}
        subject={subject}
        onEnsureDraftSaved={handleSaveDraft}
        onActivityChanged={onActivityChanged}
        onNotify={onNotify}
        onClose={() => setSocialDrawerOpen(false)}
      />
    </section>
  );
};
