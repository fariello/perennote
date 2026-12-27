import type {
  BackgroundJobSnapshot,
  Campaign,
  CampaignItem,
  CampaignItemPayload,
  CampaignPayload,
  CardDraft,
  CardDraftPayload,
  DirectoryDuplicateMatch,
  DirectoryEntry,
  DirectoryEntryCreate,
  DirectoryPromotePayload,
  DuplicateSuggestion,
  MergePeopleResult,
  GenerationJob,
  GenerationJobCreatePayload,
  GenerationVariant,
  Household,
  HouseholdPayload,
  Interaction,
  InteractionCreatePayload,
  JobSseSnapshot,
  LinkedInConnectionStatus,
  LinkedInVisibility,
  LLMBackend,
  LLMBackendPayload,
  LLMCapabilities,
  MediaAsset,
  MediaAssetKind,
  OccasionDate,
  OccasionDateInput,
  Person,
  PersonChannel,
  PersonChannelInput,
  PersonPayload,
  PngSizePreset,
  PreviewResponse,
  ScheduledJob,
  SendOrSchedulePayload,
  SentMessage,
  ShareAssistPayload,
  ShareAssistPlatform,
  Signer,
  SignerGroup,
  SignerGroupPayload,
  SignerPayload,
  SocialPost,
  StudioConfig,
  TodayUpcomingResponse,
  WorkspaceUpdatePayload,
  XlsxImportStats,
} from "../types/api";

const STATE_CHANGING_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);
const CSRF_COOKIE_NAME = "perennote_csrf";
const CSRF_HEADER_NAME = "X-CSRF-Token";
const CSRF_REQUESTED_WITH_HEADER = "X-Requested-With";
const CSRF_REQUESTED_WITH_VALUE = "perennote-app";

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;
  readonly friendlyMessage: string;

  constructor(status: number, detail: string) {
    const friendly = formatFriendlyHttpError(status, detail);
    super(friendly);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.friendlyMessage = friendly;
  }
}

function formatFriendlyHttpError(status: number, detail: string): string {
  const cleanDetail = detail.trim();
  if (status === 401) {
    return cleanDetail
      ? `Authentication required (HTTP 401): ${cleanDetail}`
      : "Authentication required (HTTP 401). Sign in or check reverse-proxy authentication.";
  }
  if (status === 403) {
    return cleanDetail
      ? `Access or CSRF check refused (HTTP 403): ${cleanDetail}`
      : "Request refused (HTTP 403). Reload the page to refresh your session and CSRF token.";
  }
  if (status === 413) {
    return cleanDetail
      ? `File too large (HTTP 413): ${cleanDetail}`
      : "Uploaded file exceeds the maximum allowed size (HTTP 413).";
  }
  if (status === 415) {
    return cleanDetail
      ? `Unsupported media type (HTTP 415): ${cleanDetail}`
      : "Unsupported file format (HTTP 415). Only JPEG, PNG, and WebP images are accepted.";
  }
  if (status === 422) {
    return cleanDetail
      ? `Validation error (HTTP 422): ${cleanDetail}`
      : "Validation error (HTTP 422). Check the highlighted inputs and try again.";
  }
  if (status === 404) {
    return cleanDetail
      ? `Not found (HTTP 404): ${cleanDetail}`
      : "The requested record was not found (HTTP 404).";
  }
  if (status === 409) {
    return cleanDetail
      ? `Conflict (HTTP 409): ${cleanDetail}`
      : "This action conflicts with the current record state (HTTP 409).";
  }
  if (status === 502) {
    return cleanDetail
      ? `Mail delivery error (HTTP 502): ${cleanDetail}`
      : "Upstream mail transport failed (HTTP 502).";
  }
  return cleanDetail
    ? `Request failed (HTTP ${status}): ${cleanDetail}`
    : `Request failed with HTTP status ${status}.`;
}

export function resolveApiUrl(
  path: string,
  query?: Record<string, string | number | boolean | null | undefined>,
): string {
  const normalizedPath = path.replace(/^\/+/, "");
  const baseUri =
    typeof document !== "undefined" && document.baseURI
      ? document.baseURI
      : window.location.href;
  const url = new URL(normalizedPath, baseUri);
  if (query) {
    for (const [key, val] of Object.entries(query)) {
      if (val !== undefined && val !== null && val !== "") {
        url.searchParams.set(key, String(val));
      }
    }
  }
  return url.toString();
}

function readCookie(name: string): string | null {
  if (typeof document === "undefined" || !document.cookie) {
    return null;
  }
  const prefix = `${name}=`;
  const parts = document.cookie.split(";");
  for (const part of parts) {
    const trimmed = part.trim();
    if (trimmed.startsWith(prefix)) {
      return decodeURIComponent(trimmed.slice(prefix.length));
    }
  }
  return null;
}

async function extractErrorDetail(response: Response): Promise<string> {
  const contentType = response.headers.get("content-type") || "";
  if (contentType.includes("application/json")) {
    try {
      const data = (await response.json()) as {
        detail?: string | Array<{ msg?: string; loc?: unknown[] }>;
      };
      if (typeof data.detail === "string") {
        return data.detail;
      }
      if (Array.isArray(data.detail)) {
        return data.detail
          .map((item) => {
            const loc = Array.isArray(item.loc)
              ? item.loc.slice(1).join(".")
              : "";
            return loc ? `${loc}: ${item.msg || "invalid"}` : item.msg || "invalid";
          })
          .join("; ");
      }
    } catch {
      return response.statusText || "";
    }
  }
  try {
    const text = await response.text();
    return text.slice(0, 300);
  } catch {
    return response.statusText || "";
  }
}

interface RequestOptions {
  method?: string;
  body?: unknown;
  query?: Record<string, string | number | boolean | null | undefined>;
  signal?: AbortSignal;
}

class PerennoteApiClient {
  private buildMutationHeaders(base?: HeadersInit): Headers {
    const headers = new Headers(base);
    headers.set(CSRF_REQUESTED_WITH_HEADER, CSRF_REQUESTED_WITH_VALUE);
    const cookieToken = readCookie(CSRF_COOKIE_NAME);
    if (cookieToken) {
      headers.set(CSRF_HEADER_NAME, cookieToken);
    }
    return headers;
  }

  private async request<T>(path: string, options: RequestOptions = {}): Promise<T> {
    const method = (options.method || "GET").toUpperCase();
    const url = resolveApiUrl(path, options.query);
    const isMutation = STATE_CHANGING_METHODS.has(method);
    const headers = isMutation ? this.buildMutationHeaders() : new Headers();
    headers.set("Accept", "application/json");

    let body: BodyInit | undefined;
    if (options.body instanceof FormData) {
      body = options.body;
    } else if (options.body !== undefined) {
      headers.set("Content-Type", "application/json");
      body = JSON.stringify(options.body);
    }

    let response: Response;
    try {
      response = await fetch(url, {
        method,
        credentials: "same-origin",
        headers,
        body,
        signal: options.signal,
      });
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") {
        throw err;
      }
      throw new ApiError(
        0,
        "Unable to reach the Perennote server. Check your network connection or local server status.",
      );
    }

    if (!response.ok) {
      const detail = await extractErrorDetail(response);
      throw new ApiError(response.status, detail);
    }

    return (await response.json()) as T;
  }

  // Config & Workspace
  async getConfig(): Promise<StudioConfig> {
    return this.request<StudioConfig>("api/config");
  }

  async updateWorkspace(payload: WorkspaceUpdatePayload): Promise<{
    workspace: Record<string, unknown>;
  }> {
    return this.request("api/workspace", { method: "PATCH", body: payload });
  }

  async previewCard(
    payload: Record<string, unknown>,
    signal?: AbortSignal,
  ): Promise<PreviewResponse> {
    return this.request<PreviewResponse>("api/preview", {
      method: "POST",
      body: payload,
      signal,
    });
  }

  // People & Channels
  async listPeople(params?: {
    q?: string;
    circle?: string;
    household_id?: string;
  }): Promise<Person[]> {
    const res = await this.request<{ people: Person[] }>("api/people", {
      query: params,
    });
    return res.people;
  }

  async createPerson(payload: PersonPayload): Promise<Person> {
    const res = await this.request<{ person: Person }>("api/people", {
      method: "POST",
      body: payload,
    });
    return res.person;
  }

  async updatePerson(personId: string, payload: PersonPayload): Promise<Person> {
    const res = await this.request<{ person: Person }>(
      `api/people/${encodeURIComponent(personId)}`,
      {
        method: "PATCH",
        body: payload,
      },
    );
    return res.person;
  }

  async deletePerson(personId: string): Promise<void> {
    await this.request(`api/people/${encodeURIComponent(personId)}`, {
      method: "DELETE",
    });
  }

  async createPersonChannel(
    personId: string,
    payload: PersonChannelInput,
  ): Promise<PersonChannel> {
    const res = await this.request<{ channel: PersonChannel }>(
      `api/people/${encodeURIComponent(personId)}/channels`,
      {
        method: "POST",
        body: payload,
      },
    );
    return res.channel;
  }

  async updatePersonChannel(
    channelId: string,
    payload: Partial<PersonChannelInput>,
  ): Promise<PersonChannel> {
    const res = await this.request<{ channel: PersonChannel }>(
      `api/person-channels/${encodeURIComponent(channelId)}`,
      {
        method: "PATCH",
        body: payload,
      },
    );
    return res.channel;
  }

  async deletePersonChannel(channelId: string): Promise<void> {
    await this.request(`api/person-channels/${encodeURIComponent(channelId)}`, {
      method: "DELETE",
    });
  }

  // Occasion Dates & Today/Upcoming
  async createOccasionDate(
    personId: string,
    payload: OccasionDateInput,
  ): Promise<OccasionDate> {
    const res = await this.request<{ occasion_date: OccasionDate }>(
      `api/people/${encodeURIComponent(personId)}/occasion-dates`,
      {
        method: "POST",
        body: payload,
      },
    );
    return res.occasion_date;
  }

  async updateOccasionDate(
    occasionId: string,
    payload: Partial<OccasionDateInput>,
  ): Promise<OccasionDate> {
    const res = await this.request<{ occasion_date: OccasionDate }>(
      `api/occasion-dates/${encodeURIComponent(occasionId)}`,
      {
        method: "PATCH",
        body: payload,
      },
    );
    return res.occasion_date;
  }

  async deleteOccasionDate(occasionId: string): Promise<void> {
    await this.request(`api/occasion-dates/${encodeURIComponent(occasionId)}`, {
      method: "DELETE",
    });
  }

  async getTodayUpcoming(params?: {
    days?: number;
    as_of?: string;
  }): Promise<TodayUpcomingResponse> {
    return this.request<TodayUpcomingResponse>("api/today-upcoming", {
      query: params,
    });
  }

  // Directory Entries
  async listDirectory(params?: {
    q?: string;
    unpromoted_only?: boolean;
    limit?: number;
  }): Promise<DirectoryEntry[]> {
    const res = await this.request<{ entries: DirectoryEntry[] }>("api/directory", {
      query: params,
    });
    return res.entries;
  }

  async createDirectoryEntry(
    payload: DirectoryEntryCreate,
  ): Promise<DirectoryEntry> {
    const res = await this.request<{ entry: DirectoryEntry }>("api/directory", {
      method: "POST",
      body: payload,
    });
    return res.entry;
  }

  async listDuplicatePeople(includeIgnored = false): Promise<DuplicateSuggestion[]> {
    const qs = includeIgnored ? "?include_ignored=true" : "";
    const res = await this.request<{ suggestions: DuplicateSuggestion[] }>(
      `api/people/duplicates${qs}`,
    );
    return res.suggestions;
  }

  async ignoreDuplicatePair(
    personAId: string,
    personBId: string,
    reason = "",
  ): Promise<{ ignored: boolean; person_a_id: string; person_b_id: string }> {
    return this.request("api/people/duplicates/ignore", {
      method: "POST",
      body: { person_a_id: personAId, person_b_id: personBId, reason },
    });
  }

  async unignoreDuplicatePair(
    personAId: string,
    personBId: string,
  ): Promise<{ ignored: boolean; person_a_id: string; person_b_id: string }> {
    return this.request("api/people/duplicates/unignore", {
      method: "POST",
      body: { person_a_id: personAId, person_b_id: personBId },
    });
  }

  async mergePeople(
    keepPersonId: string,
    mergePersonId: string,
    fields: Record<string, unknown>,
  ): Promise<MergePeopleResult> {
    return this.request("api/people/merge", {
      method: "POST",
      body: {
        keep_person_id: keepPersonId,
        merge_person_id: mergePersonId,
        fields,
      },
    });
  }

  async listDirectoryDuplicates(entryId: string): Promise<DirectoryDuplicateMatch[]> {
    const res = await this.request<{ matches: DirectoryDuplicateMatch[] }>(
      `api/directory/${encodeURIComponent(entryId)}/duplicates`,
    );
    return res.matches;
  }

  async promoteDirectoryEntry(
    entryId: string,
    payload?: DirectoryPromotePayload,
  ): Promise<{
    already_promoted: boolean;
    linked_existing?: boolean;
    entry: DirectoryEntry;
    person: Person;
  }> {
    return this.request(
      `api/directory/${encodeURIComponent(entryId)}/promote`,
      {
        method: "POST",
        body: payload || {},
      },
    );
  }

  // Households
  async listHouseholds(): Promise<Household[]> {
    const res = await this.request<{ households: Household[] }>("api/households");
    return res.households;
  }

  async createHousehold(payload: HouseholdPayload): Promise<Household> {
    const res = await this.request<{ household: Household }>("api/households", {
      method: "POST",
      body: payload,
    });
    return res.household;
  }

  async updateHousehold(
    householdId: string,
    payload: HouseholdPayload,
  ): Promise<Household> {
    const res = await this.request<{ household: Household }>(
      `api/households/${encodeURIComponent(householdId)}`,
      {
        method: "PATCH",
        body: payload,
      },
    );
    return res.household;
  }

  async deleteHousehold(householdId: string): Promise<void> {
    await this.request(`api/households/${encodeURIComponent(householdId)}`, {
      method: "DELETE",
    });
  }

  // Campaigns & Items
  async listCampaigns(): Promise<Campaign[]> {
    const res = await this.request<{ campaigns: Campaign[] }>("api/campaigns");
    return res.campaigns;
  }

  async createCampaign(payload: CampaignPayload): Promise<Campaign> {
    const res = await this.request<{ campaign: Campaign }>("api/campaigns", {
      method: "POST",
      body: payload,
    });
    return res.campaign;
  }

  async getCampaign(
    campaignId: string,
  ): Promise<{ campaign: Campaign; items: CampaignItem[] }> {
    return this.request(`api/campaigns/${encodeURIComponent(campaignId)}`);
  }

  async updateCampaign(
    campaignId: string,
    payload: CampaignPayload,
  ): Promise<Campaign> {
    const res = await this.request<{ campaign: Campaign }>(
      `api/campaigns/${encodeURIComponent(campaignId)}`,
      {
        method: "PATCH",
        body: payload,
      },
    );
    return res.campaign;
  }

  async deleteCampaign(campaignId: string): Promise<void> {
    await this.request(`api/campaigns/${encodeURIComponent(campaignId)}`, {
      method: "DELETE",
    });
  }

  async createCampaignItem(
    campaignId: string,
    payload: CampaignItemPayload,
  ): Promise<CampaignItem> {
    const res = await this.request<{ item: CampaignItem }>(
      `api/campaigns/${encodeURIComponent(campaignId)}/items`,
      {
        method: "POST",
        body: payload,
      },
    );
    return res.item;
  }

  async updateCampaignItem(
    itemId: string,
    payload: CampaignItemPayload,
  ): Promise<CampaignItem> {
    const res = await this.request<{ item: CampaignItem }>(
      `api/campaign-items/${encodeURIComponent(itemId)}`,
      {
        method: "PATCH",
        body: payload,
      },
    );
    return res.item;
  }

  async deleteCampaignItem(itemId: string): Promise<void> {
    await this.request(`api/campaign-items/${encodeURIComponent(itemId)}`, {
      method: "DELETE",
    });
  }

  // Card Drafts
  async listDrafts(params?: {
    campaign_item_id?: string;
    person_id?: string;
    household_id?: string;
    ad_hoc_only?: boolean;
  }): Promise<CardDraft[]> {
    const res = await this.request<{ drafts: CardDraft[] }>("api/drafts", {
      query: params,
    });
    return res.drafts;
  }

  async createDraft(payload: CardDraftPayload): Promise<CardDraft> {
    const res = await this.request<{ draft: CardDraft }>("api/drafts", {
      method: "POST",
      body: payload,
    });
    return res.draft;
  }

  async updateDraft(
    draftId: string,
    payload: CardDraftPayload,
  ): Promise<CardDraft> {
    const res = await this.request<{ draft: CardDraft }>(
      `api/drafts/${encodeURIComponent(draftId)}`,
      {
        method: "PATCH",
        body: payload,
      },
    );
    return res.draft;
  }

  async deleteDraft(draftId: string): Promise<void> {
    await this.request(`api/drafts/${encodeURIComponent(draftId)}`, {
      method: "DELETE",
    });
  }

  // Interactions Timeline
  async listInteractions(params?: {
    person_id?: string;
    interaction_type?: string;
    limit?: number;
  }): Promise<Interaction[]> {
    const res = await this.request<{ interactions: Interaction[] }>(
      "api/interactions",
      { query: params },
    );
    return res.interactions;
  }

  async createInteraction(
    payload: InteractionCreatePayload,
  ): Promise<Interaction> {
    const res = await this.request<{ interaction: Interaction }>(
      "api/interactions",
      {
        method: "POST",
        body: payload,
      },
    );
    return res.interaction;
  }

  // Send, Schedule, Sent History
  async sendEmail(payload: SendOrSchedulePayload): Promise<{
    ok: boolean;
    sent_message: SentMessage;
    interaction: Interaction | null;
  }> {
    return this.request("api/send", {
      method: "POST",
      body: payload,
    });
  }

  async listScheduledJobs(status?: string): Promise<ScheduledJob[]> {
    const res = await this.request<{ jobs: ScheduledJob[] }>(
      "api/scheduled-jobs",
      { query: { status } },
    );
    return res.jobs;
  }

  async createScheduledJob(
    payload: SendOrSchedulePayload,
  ): Promise<ScheduledJob> {
    const res = await this.request<{ ok: boolean; job: ScheduledJob }>(
      "api/scheduled-jobs",
      {
        method: "POST",
        body: payload,
      },
    );
    return res.job;
  }

  async cancelScheduledJob(jobId: string): Promise<ScheduledJob> {
    const res = await this.request<{ ok: boolean; job: ScheduledJob }>(
      `api/scheduled-jobs/${encodeURIComponent(jobId)}/cancel`,
      {
        method: "POST",
        body: {},
      },
    );
    return res.job;
  }

  async listSentMessages(params?: {
    person_id?: string;
    household_id?: string;
    limit?: number;
  }): Promise<SentMessage[]> {
    const res = await this.request<{ sent_messages: SentMessage[] }>(
      "api/sent-messages",
      { query: params },
    );
    return res.sent_messages;
  }

  // Signers, Signer Groups, and Media Library
  async listSigners(): Promise<Signer[]> {
    const res = await this.request<{ signers: Signer[] }>("api/signers");
    return res.signers;
  }

  async createSigner(payload: SignerPayload): Promise<Signer> {
    const res = await this.request<{ signer: Signer }>("api/signers", {
      method: "POST",
      body: payload,
    });
    return res.signer;
  }

  async updateSigner(signerId: string, payload: SignerPayload): Promise<Signer> {
    const res = await this.request<{ signer: Signer }>(
      `api/signers/${encodeURIComponent(signerId)}`,
      {
        method: "PATCH",
        body: payload,
      },
    );
    return res.signer;
  }

  async deleteSigner(signerId: string): Promise<void> {
    await this.request(`api/signers/${encodeURIComponent(signerId)}`, {
      method: "DELETE",
    });
  }

  async listSignerGroups(): Promise<SignerGroup[]> {
    const res = await this.request<{ signer_groups: SignerGroup[] }>("api/signer-groups");
    return res.signer_groups;
  }

  async createSignerGroup(payload: SignerGroupPayload): Promise<SignerGroup> {
    const res = await this.request<{ signer_group: SignerGroup }>("api/signer-groups", {
      method: "POST",
      body: payload,
    });
    return res.signer_group;
  }

  async updateSignerGroup(
    groupId: string,
    payload: SignerGroupPayload,
  ): Promise<SignerGroup> {
    const res = await this.request<{ signer_group: SignerGroup }>(
      `api/signer-groups/${encodeURIComponent(groupId)}`,
      {
        method: "PATCH",
        body: payload,
      },
    );
    return res.signer_group;
  }

  async reorderSignerGroupMembers(
    groupId: string,
    memberSignerIds: string[],
  ): Promise<SignerGroup> {
    const res = await this.request<{ signer_group: SignerGroup }>(
      `api/signer-groups/${encodeURIComponent(groupId)}/members`,
      {
        method: "PUT",
        body: { member_signer_ids: memberSignerIds },
      },
    );
    return res.signer_group;
  }

  async deleteSignerGroup(groupId: string): Promise<void> {
    await this.request(`api/signer-groups/${encodeURIComponent(groupId)}`, {
      method: "DELETE",
    });
  }

  async listMediaAssets(assetKind?: MediaAssetKind | ""): Promise<MediaAsset[]> {
    const res = await this.request<{ media_assets: MediaAsset[] }>("api/media", {
      query: assetKind ? { asset_kind: assetKind } : undefined,
    });
    return res.media_assets;
  }

  async uploadMediaAsset(
    file: File,
    opts: {
      asset_kind: MediaAssetKind;
      alt_text?: string;
      caption?: string;
      crop?: { x: number; y: number; w: number; h: number } | null;
    },
  ): Promise<MediaAsset> {
    const form = new FormData();
    form.append("file", file);
    form.append("asset_kind", opts.asset_kind);
    if (opts.alt_text !== undefined) {
      form.append("alt_text", opts.alt_text);
    }
    if (opts.caption !== undefined) {
      form.append("caption", opts.caption);
    }
    if (opts.crop) {
      form.append("crop_x", String(Math.round(opts.crop.x)));
      form.append("crop_y", String(Math.round(opts.crop.y)));
      form.append("crop_w", String(Math.round(opts.crop.w)));
      form.append("crop_h", String(Math.round(opts.crop.h)));
    }
    const res = await this.request<{ media_asset: MediaAsset }>("api/media", {
      method: "POST",
      body: form,
    });
    return res.media_asset;
  }

  async updateMediaAsset(
    mediaId: string,
    payload: { alt_text?: string; caption?: string },
  ): Promise<MediaAsset> {
    const res = await this.request<{ media_asset: MediaAsset }>(
      `api/media/${encodeURIComponent(mediaId)}`,
      {
        method: "PATCH",
        body: payload,
      },
    );
    return res.media_asset;
  }

  async deleteMediaAsset(mediaId: string): Promise<void> {
    await this.request(`api/media/${encodeURIComponent(mediaId)}`, {
      method: "DELETE",
    });
  }

  // .xlsx Import & Export
  async importXlsx(file: File, overwrite = false): Promise<XlsxImportStats> {
    const form = new FormData();
    form.append("file", file);
    const res = await this.request<{ ok: boolean; stats: XlsxImportStats }>(
      "api/xlsx/import",
      {
        method: "POST",
        body: form,
        query: { overwrite },
      },
    );
    return res.stats;
  }

  async downloadXlsx(): Promise<string> {
    const url = resolveApiUrl("api/xlsx/export");
    const response = await fetch(url, {
      method: "GET",
      credentials: "same-origin",
    });
    if (!response.ok) {
      const detail = await extractErrorDetail(response);
      throw new ApiError(response.status, detail);
    }
    const blob = await response.blob();
    const disposition = response.headers.get("content-disposition") || "";
    const match = /filename="?([^"]+)"?/i.exec(disposition);
    const filename = match ? match[1] : "perennote-export.xlsx";
    const objectUrl = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = objectUrl;
    anchor.download = filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
    return filename;
  }

  // LLM Backends, Writing Style Profiles, and Async Generation Jobs
  async listLlmBackends(): Promise<{
    backends: LLMBackend[];
    capabilities: LLMCapabilities;
  }> {
    return this.request("api/llm-backends");
  }

  async createLlmBackend(payload: LLMBackendPayload): Promise<{
    backend: LLMBackend;
    capabilities: LLMCapabilities;
  }> {
    return this.request("api/llm-backends", {
      method: "POST",
      body: payload,
    });
  }

  async updateLlmBackend(
    backendId: string,
    payload: LLMBackendPayload,
  ): Promise<{
    backend: LLMBackend;
    capabilities: LLMCapabilities;
  }> {
    return this.request(`api/llm-backends/${encodeURIComponent(backendId)}`, {
      method: "PATCH",
      body: payload,
    });
  }

  async deleteLlmBackend(backendId: string): Promise<{
    deleted: boolean;
    id: string;
    capabilities: LLMCapabilities;
  }> {
    return this.request(`api/llm-backends/${encodeURIComponent(backendId)}`, {
      method: "DELETE",
    });
  }

  async updateWritingStyle(writingStyleMd: string): Promise<{
    ok: boolean;
    writing_style_md: string;
  }> {
    return this.request("api/writing-style", {
      method: "PUT",
      body: { writing_style_md: writingStyleMd },
    });
  }

  async updateSignerGroupStyleNotes(
    groupId: string,
    styleNotesMd: string,
  ): Promise<{
    ok: boolean;
    signer_group_id: string;
    style_notes_md: string;
  }> {
    return this.request(
      `api/signer-groups/${encodeURIComponent(groupId)}/style-notes`,
      {
        method: "PUT",
        body: { style_notes_md: styleNotesMd },
      },
    );
  }

  async importWritingStyleMarkdown(
    file: File,
    signerGroupId?: string | null,
  ): Promise<{
    ok: boolean;
    target: string;
    signer_group_id: string | null;
    writing_style_md?: string;
    style_notes_md?: string;
    byte_size: number;
  }> {
    const form = new FormData();
    form.append("file", file);
    if (signerGroupId) {
      form.append("signer_group_id", signerGroupId);
    }
    return this.request("api/writing-style/import", {
      method: "POST",
      body: form,
    });
  }

  async downloadWritingStyleMarkdown(
    signerGroupId?: string | null,
  ): Promise<string> {
    const url = resolveApiUrl("api/writing-style/export", {
      signer_group_id: signerGroupId || undefined,
    });
    const response = await fetch(url, {
      method: "GET",
      credentials: "same-origin",
    });
    if (!response.ok) {
      const detail = await extractErrorDetail(response);
      throw new ApiError(response.status, detail);
    }
    const blob = await response.blob();
    const disposition = response.headers.get("content-disposition") || "";
    const match = /filename="?([^"]+)"?/i.exec(disposition);
    const filename = match
      ? match[1]
      : signerGroupId
        ? "signer-group-style.md"
        : "writing-style.md";
    const objectUrl = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = objectUrl;
    anchor.download = filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
    return filename;
  }

  async createGenerationJob(
    payload: GenerationJobCreatePayload,
  ): Promise<GenerationJob> {
    const res = await this.request<{ job: GenerationJob }>(
      "api/generation-jobs",
      {
        method: "POST",
        body: payload,
      },
    );
    return res.job;
  }

  async getGenerationJob(jobId: string): Promise<GenerationJob> {
    const res = await this.request<{ job: GenerationJob }>(
      `api/generation-jobs/${encodeURIComponent(jobId)}`,
    );
    return res.job;
  }

  async applyGenerationVariant(
    jobId: string,
    payload: {
      variant_index: number;
      card_draft_id?: string | null;
      person_id?: string | null;
      household_id?: string | null;
      signer_group_id?: string | null;
      template?: string | null;
    },
  ): Promise<{
    ok: boolean;
    draft: CardDraft;
    variant: GenerationVariant;
  }> {
    return this.request(
      `api/generation-jobs/${encodeURIComponent(jobId)}/apply`,
      {
        method: "POST",
        body: payload,
      },
    );
  }

  openJobEventSource(jobId: string): EventSource {
    const url = resolveApiUrl(`api/jobs/${encodeURIComponent(jobId)}/events`);
    return new EventSource(url, { withCredentials: true });
  }

  async getJobStatus(jobId: string): Promise<JobSseSnapshot> {
    const res = await this.request<{ job: JobSseSnapshot }>(
      `api/jobs/${encodeURIComponent(jobId)}`,
    );
    return res.job;
  }

  // Card-to-PNG Rendering, Share Assist, and LinkedIn Publishing
  async enqueuePngRender(
    draftId: string,
    payload: {
      size: PngSizePreset;
      omit_private_footer: boolean;
      timeout_seconds?: number;
    },
  ): Promise<BackgroundJobSnapshot> {
    const res = await this.request<{ job: BackgroundJobSnapshot }>(
      `api/card-drafts/${encodeURIComponent(draftId)}/render-png`,
      {
        method: "POST",
        body: payload,
      },
    );
    return res.job;
  }

  async fetchPngRenderBlob(mediaAssetId: string): Promise<{ blob: Blob; filename: string }> {
    const url = resolveApiUrl(`api/png-renders/${encodeURIComponent(mediaAssetId)}`);
    const response = await fetch(url, {
      method: "GET",
      credentials: "same-origin",
    });
    if (!response.ok) {
      const detail = await extractErrorDetail(response);
      throw new ApiError(response.status, detail);
    }
    const blob = await response.blob();
    const disposition = response.headers.get("content-disposition") || "";
    const match = /filename="?([^"]+)"?/i.exec(disposition);
    const filename = match ? match[1] : `perennote-card-${mediaAssetId.slice(0, 8)}.png`;
    return { blob, filename };
  }

  async getShareAssist(
    draftId: string,
    opts?: { omit_private_footer?: boolean; media_asset_id?: string | null },
  ): Promise<ShareAssistPayload> {
    return this.request<ShareAssistPayload>(
      `api/card-drafts/${encodeURIComponent(draftId)}/share-assist`,
      {
        query: {
          omit_private_footer: opts?.omit_private_footer ?? true,
          media_asset_id: opts?.media_asset_id || undefined,
        },
      },
    );
  }

  async logShareAssist(payload: {
    card_draft_id?: string | null;
    media_asset_id?: string | null;
    platform: ShareAssistPlatform;
    caption: string;
    recipient_person_ids?: string[];
    summary?: string;
  }): Promise<{
    ok: boolean;
    social_post: SocialPost;
    interaction: Interaction | null;
  }> {
    return this.request("api/share-assist/log", {
      method: "POST",
      body: payload,
    });
  }

  async getLinkedInStatus(cardDraftId?: string | null): Promise<{
    connection: LinkedInConnectionStatus;
    posts: SocialPost[];
  }> {
    return this.request("api/social/linkedin/status", {
      query: { card_draft_id: cardDraftId || undefined },
    });
  }

  async startLinkedInConnect(): Promise<{
    provider: string;
    authorize_url: string;
    state: string;
    code_challenge_method: string;
    expires_in_seconds: number;
  }> {
    return this.request("api/social/linkedin/connect", {
      method: "POST",
      body: {},
    });
  }

  async disconnectLinkedIn(): Promise<{
    ok: boolean;
    disconnected: boolean;
    connection: LinkedInConnectionStatus;
  }> {
    return this.request("api/social/linkedin/disconnect", {
      method: "DELETE",
    });
  }

  async publishToLinkedIn(payload: {
    card_draft_id: string;
    media_asset_id?: string | null;
    caption: string;
    visibility: LinkedInVisibility;
    recipient_person_ids?: string[];
    confirm_publish: boolean;
  }): Promise<{
    job: BackgroundJobSnapshot;
    social_post: SocialPost;
  }> {
    return this.request("api/social/linkedin/publish", {
      method: "POST",
      body: payload,
    });
  }
}

export const apiClient = new PerennoteApiClient();
