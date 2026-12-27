export interface CategoryOption {
  id: string;
  label: string;
}

export interface TemplateSummary {
  id: string;
  name: string;
  category: string;
  description?: string;
  default_subject?: string;
  default_title?: string;
  default_subtitle?: string;
  default_salutation?: string;
  default_closing?: string;
  style?: Record<string, unknown>;
}

export type LLMDriverType =
  | "openai_compatible"
  | "anthropic"
  | "agy"
  | "opencode"
  | "kiro-cli"
  | "claude"
  | "codex";

export interface LLMCapabilities {
  mode: string;
  local_cli_allowed: boolean;
  configured_backend_count: number;
  enabled_backend_count: number;
  default_backend_id: string | null;
  supported_cli_drivers: string[];
  supported_http_drivers: string[];
}

export interface LLMBackend {
  id: string;
  workspace_id: string;
  name: string;
  driver_type: LLMDriverType | string;
  is_local_cli: boolean;
  model: string;
  base_url: string;
  has_api_key: boolean;
  config: Record<string, unknown>;
  is_default: boolean;
  enabled: boolean;
  created_at: string | null;
  updated_at: string | null;
}

export interface LLMBackendPayload {
  name?: string;
  driver_type?: LLMDriverType | string;
  model?: string;
  base_url?: string;
  api_key?: string | null;
  clear_api_key?: boolean;
  config?: Record<string, unknown>;
  is_default?: boolean;
  enabled?: boolean;
}

export interface GenerationVariant {
  label: string;
  subject: string;
  salutation: string;
  paragraphs: string[];
  closing: string;
}

export interface GenerationJob {
  id: string;
  job_id: string;
  workspace_id: string;
  card_draft_id: string | null;
  llm_backend_id: string | null;
  status: "queued" | "running" | "succeeded" | "failed" | "timed_out" | string;
  occasion_type: string;
  signer_group_id: string | null;
  include_writing_style: boolean;
  variants: GenerationVariant[];
  variants_count: number;
  error: string;
  timeout_seconds: number;
  terminal: boolean;
  started_at: string | null;
  finished_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface GenerationJobCreatePayload {
  llm_backend_id?: string | null;
  card_draft_id?: string | null;
  person_id?: string | null;
  household_id?: string | null;
  signer_group_id?: string | null;
  occasion_type?: string;
  approved_context?: string;
  private_context?: string;
  include_writing_style?: boolean;
  user_guidance?: string;
  timeout_seconds?: number;
}

export interface JobSseSnapshot {
  job_id: string;
  job_kind: string;
  job_type: string;
  status: string;
  error: string;
  result?: Record<string, unknown>;
  variants_count?: number;
  started_at?: string | null;
  finished_at?: string | null;
  updated_at?: string | null;
  terminal: boolean;
}

export type PngSizePreset = "1200x630" | "1080x1080";

export type ShareAssistPlatform =
  | "facebook_personal"
  | "linkedin_dm"
  | "sms"
  | "whatsapp";

export type LinkedInVisibility = "connections" | "public";

export interface BackgroundJobSnapshot {
  id: string;
  job_id: string;
  job_kind: string;
  workspace_id: string;
  card_draft_id: string | null;
  job_type: string;
  status: "queued" | "running" | "succeeded" | "failed" | "timed_out" | string;
  result: Record<string, unknown>;
  error: string;
  timeout_seconds: number;
  terminal: boolean;
  started_at: string | null;
  finished_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface PngRenderResult {
  media_asset_id: string;
  card_draft_id: string;
  blob_key: string;
  content_type: string;
  byte_size: number;
  width: number;
  height: number;
  size: PngSizePreset | string;
  sha256: string;
  filename: string;
  omit_private_footer: boolean;
  download_url: string;
}

export interface ShareAssistProfileLink {
  label: string;
  channel_type: string;
  url: string | null;
  blocked_unsafe: boolean;
}

export interface ShareAssistRecipient {
  person_id: string;
  name: string;
  profile_links: ShareAssistProfileLink[];
}

export interface ShareAssistPayload {
  card_draft_id: string;
  omit_private_footer: boolean;
  captions: Record<ShareAssistPlatform, string>;
  png_media_asset_id: string | null;
  png_download_url: string | null;
  recipients: ShareAssistRecipient[];
  recipient_person_ids: string[];
  honest_limits_notice: string;
}

export interface SocialPost {
  id: string;
  workspace_id: string;
  card_draft_id: string | null;
  media_asset_id: string | null;
  platform: string;
  visibility: string;
  caption: string;
  status: string;
  external_post_id: string;
  external_url: string;
  error: string;
  published_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface LinkedInConnectionStatus {
  provider: string;
  configured: boolean;
  connected: boolean;
  member_urn: string;
  member_name: string;
  scope: string;
  expires_at: string | null;
  connected_at: string | null;
  has_refresh_token: boolean;
}

export interface StudioConfig {
  workspace_id: string;
  workspace_name: string;
  from_email: string;
  from_name: string;
  default_bcc_email: string;
  location: string;
  default_footer: string;
  writing_style_md: string;
  smtp_configured: boolean;
  mode?: string;
  local_cli_allowed?: boolean;
  llm_backend_count: number;
  llm_default_backend_id?: string | null;
  llm_capabilities?: LLMCapabilities;
  authenticated_user: string;
  role: string;
  csrf_token: string;
  current_month_year: string;
  categories: CategoryOption[];
  templates: TemplateSummary[];
  summary: {
    people: number;
    households: number;
    campaigns: number;
  };
}

export interface WorkspaceUpdatePayload {
  name?: string;
  from_name?: string;
  from_email?: string;
  default_bcc_email?: string;
  location?: string;
  default_footer_key?: string;
  writing_style_md?: string;
}

export type ChannelType =
  | "email"
  | "work_email"
  | "phone"
  | "linkedin"
  | "postal"
  | "website"
  | "social"
  | "other";

export interface PersonChannel {
  id: string;
  workspace_id: string;
  person_id: string;
  channel_type: string;
  label: string;
  value: string;
  is_primary: boolean;
  verified: boolean;
  source: string;
  created_at: string | null;
  updated_at: string | null;
}

export interface PersonChannelInput {
  channel_type: string;
  label?: string;
  value: string;
  is_primary?: boolean;
  verified?: boolean;
  source?: string;
}

export type OccasionType =
  | "birthday"
  | "anniversary"
  | "work_anniversary"
  | "follow_up"
  | "custom";

export type RecurrenceType = "annual" | "none";

export interface OccasionDate {
  id: string;
  workspace_id: string;
  person_id: string;
  occasion_type: OccasionType;
  label: string;
  raw_date: string;
  month: number | null;
  day: number | null;
  year: number | null;
  recurrence: RecurrenceType;
  notes: string;
  created_at: string | null;
  updated_at: string | null;
}

export interface OccasionDateInput {
  person_id?: string;
  occasion_type: OccasionType;
  label?: string;
  raw_date?: string;
  month?: number | null;
  day?: number | null;
  year?: number | null;
  recurrence?: RecurrenceType;
  notes?: string;
}

export interface Person {
  id: string;
  workspace_id: string;
  household_id: string | null;
  name: string;
  salutation_name: string;
  circle: string;
  history: string;
  private_notes: string;
  private_notes_url: string;
  followup_plan: string;
  geography: string;
  affiliation: string;
  position: string;
  address_source: string;
  address_source_url: string;
  evidence: string;
  evidence_url: string;
  connected_date: string;
  latest_sample: string;
  keep_in_touch_days: number | null;
  last_contacted_at: string | null;
  extra_links: Record<string, string>;
  extra_comments: Record<string, string>;
  sort_order: number;
  is_placeholder: boolean;
  channels: PersonChannel[];
  occasions: OccasionDate[];
  created_at: string | null;
  updated_at: string | null;
}

export interface PersonPayload {
  name?: string;
  household_id?: string | null;
  salutation_name?: string;
  circle?: string;
  history?: string;
  private_notes?: string;
  private_notes_url?: string;
  followup_plan?: string;
  geography?: string;
  affiliation?: string;
  position?: string;
  address_source?: string;
  address_source_url?: string;
  evidence?: string;
  evidence_url?: string;
  connected_date?: string;
  latest_sample?: string;
  keep_in_touch_days?: number | null;
  last_contacted_at?: string | null;
  extra_links?: Record<string, string>;
  extra_comments?: Record<string, string>;
  sort_order?: number;
  is_placeholder?: boolean;
  channels?: PersonChannelInput[];
  occasions?: OccasionDateInput[];
}

export interface DirectoryEntry {
  id: string;
  workspace_id: string;
  name: string;
  status_at_import: string;
  organization: string;
  role_at_export: string;
  connected_date: string;
  messages_out_in: string;
  endorsements: string;
  linkedin_url: string;
  export_email: string;
  promoted_person_id: string | null;
  extra_links: Record<string, string>;
  extra_comments: Record<string, string>;
  created_at: string | null;
  updated_at: string | null;
}

export interface DirectoryEntryCreate {
  name: string;
  status_at_import?: string;
  organization?: string;
  role_at_export?: string;
  connected_date?: string;
  messages_out_in?: string;
  endorsements?: string;
  linkedin_url?: string;
  export_email?: string;
}

export interface DirectoryPromotePayload {
  circle?: string;
  salutation_name?: string;
  campaign_id?: string | null;
  wave?: string;
  affiliation?: string | null;
  position?: string | null;
  geography?: string;
  export_email?: string | null;
  linkedin_url?: string | null;
  history?: string;
  private_notes?: string;
  private_notes_url?: string;
  followup_plan?: string;
  address_source?: string;
  keep_in_touch_days?: number | null;
  link_to_person_id?: string | null;
}

export interface DuplicateMatchReason {
  kind: string;
  label: string;
  value: string;
}

export interface DuplicatePersonSummary {
  id: string;
  name: string;
  circle: string;
  affiliation: string;
  position: string;
  geography: string;
  primary_email: string;
  channel_count: number;
}

export interface DuplicateSuggestion {
  person_a_id: string;
  person_b_id: string;
  person_a: DuplicatePersonSummary;
  person_b: DuplicatePersonSummary;
  match_reasons: DuplicateMatchReason[];
  score: number;
  ignored: boolean;
  ignored_reason: string;
}

export interface DirectoryDuplicateMatch {
  person: DuplicatePersonSummary;
  match_reasons: DuplicateMatchReason[];
  score: number;
}

export interface MergePeopleResult {
  merged: boolean;
  merged_from_id: string;
  person: Person;
  stats: Record<string, number>;
}

export interface HouseholdMemberSummary {
  id: string;
  name: string;
  salutation_name: string;
}

export interface Household {
  id: string;
  workspace_id: string;
  name: string;
  salutation_name: string;
  postal_address: string;
  notes: string;
  member_ids: string[];
  members: HouseholdMemberSummary[];
  created_at: string | null;
  updated_at: string | null;
}

export interface HouseholdPayload {
  name?: string;
  salutation_name?: string;
  postal_address?: string;
  notes?: string;
  member_ids?: string[];
}

export interface UpcomingOccasionItem {
  id: string;
  person_id: string;
  person_name: string;
  occasion_type: OccasionType;
  label: string;
  next_date: string;
  days_until: number;
  is_today: boolean;
  recurrence: RecurrenceType;
  notes: string;
}

export interface OverdueContactItem {
  person_id: string;
  person_name: string;
  circle: string;
  keep_in_touch_days: number;
  last_contacted_at: string | null;
  days_since_contact: number | null;
  days_overdue: number;
}

export interface TodayUpcomingResponse {
  as_of: string;
  lookahead_days: number;
  today: UpcomingOccasionItem[];
  upcoming_occasions: UpcomingOccasionItem[];
  overdue_contacts: OverdueContactItem[];
}

export type CampaignDecision =
  | "Review"
  | "Draft"
  | "Scheduled"
  | "Sent"
  | "Hold"
  | "Skip";

export interface Campaign {
  id: string;
  workspace_id: string;
  name: string;
  occasion_type: string;
  description: string;
  status: string;
  default_template: string;
  decision_counts?: Record<string, number>;
  created_at: string | null;
  updated_at: string | null;
}

export interface CampaignPayload {
  name?: string;
  occasion_type?: string;
  description?: string;
  status?: string;
  default_template?: string;
}

export interface CampaignItem {
  id: string;
  workspace_id: string;
  campaign_id: string;
  person_id: string | null;
  household_id: string | null;
  wave: string;
  decision: CampaignDecision;
  note_idea: string;
  note_idea_comment: string;
  approved_detail: string;
  sent_on: string;
  sort_order: number;
  created_at: string | null;
  updated_at: string | null;
}

export interface CampaignItemPayload {
  person_id?: string | null;
  household_id?: string | null;
  wave?: string;
  decision?: CampaignDecision;
  note_idea?: string;
  note_idea_comment?: string;
  approved_detail?: string;
  sent_on?: string;
  sort_order?: number;
}

export interface CardDraft {
  id: string;
  workspace_id: string;
  slug: string;
  campaign_item_id: string | null;
  person_id: string | null;
  household_id: string | null;
  signer_group_id: string | null;
  photo_media_asset_id: string | null;
  photo_layout: string;
  photo_caption: string;
  occasion_type: string;
  template: string;
  to_addrs: string[];
  subject: string;
  title: string;
  subtitle: string;
  salutation: string;
  paragraphs: string[];
  closing: string;
  include_signature_image: boolean;
  footer_style: string;
  created_at: string | null;
  updated_at: string | null;
}

export interface CardDraftPayload {
  slug?: string;
  campaign_item_id?: string | null;
  person_id?: string | null;
  household_id?: string | null;
  signer_group_id?: string | null;
  photo_media_asset_id?: string | null;
  photo_layout?: PhotoLayout;
  photo_caption?: string;
  occasion_type?: string;
  template?: string;
  to_addrs?: string[];
  subject?: string;
  title?: string;
  subtitle?: string;
  salutation?: string;
  paragraphs?: string[];
  closing?: string;
  include_signature_image?: boolean;
  footer_style?: string;
}

export type MediaAssetKind = "photo" | "signature";

export type PhotoLayout = "none" | "top_banner" | "framed_inset" | "bottom_keepsake";

export interface FooterLinkItem {
  label: string;
  href: string;
  underline?: boolean;
}

export interface MediaAsset {
  id: string;
  workspace_id: string;
  asset_kind: string;
  blob_key: string;
  content_type: string;
  byte_size: number;
  width: number | null;
  height: number | null;
  sha256: string;
  original_filename: string;
  alt_text: string;
  caption: string;
  content_url: string;
  created_at: string | null;
  updated_at: string | null;
}

export interface Signer {
  id: string;
  workspace_id: string;
  display_name: string;
  signature_name: string;
  email: string;
  title: string;
  signature_media_asset_id: string | null;
  footer_lines: string[];
  footer_links: FooterLinkItem[];
  created_at: string | null;
  updated_at: string | null;
}

export interface SignerPayload {
  display_name?: string;
  signature_name?: string;
  email?: string;
  title?: string;
  signature_media_asset_id?: string | null;
  footer_lines?: string[];
  footer_links?: FooterLinkItem[];
}

export interface SignerGroupMemberSummary {
  id: string;
  signer_id: string;
  position: number;
  display_name: string;
  signature_name: string;
  title: string;
  signature_media_asset_id: string | null;
}

export interface SignerGroup {
  id: string;
  workspace_id: string;
  name: string;
  slug: string;
  closing_default: string;
  non_signing_names: string[];
  footer_style: string;
  footer_name: string;
  footer_lines: string[];
  footer_links: FooterLinkItem[];
  style_notes_md: string;
  is_default: boolean;
  member_signer_ids: string[];
  members: SignerGroupMemberSummary[];
  created_at: string | null;
  updated_at: string | null;
}

export interface SignerGroupPayload {
  name?: string;
  slug?: string;
  closing_default?: string;
  non_signing_names?: string[];
  footer_style?: string;
  footer_name?: string;
  footer_lines?: string[];
  footer_links?: FooterLinkItem[];
  style_notes_md?: string;
  is_default?: boolean;
  member_signer_ids?: string[];
}

export interface InteractionParticipantItem {
  id: string;
  person_id: string;
  role: string;
  person_name: string;
}

export interface Interaction {
  id: string;
  workspace_id: string;
  interaction_type: string;
  direction: string;
  subject: string;
  summary: string;
  occurred_at: string | null;
  sent_message_id: string | null;
  social_post_id: string | null;
  scheduled_job_id: string | null;
  participants: InteractionParticipantItem[];
  created_at: string | null;
  updated_at: string | null;
}

export interface InteractionCreatePayload {
  interaction_type: string;
  direction?: string;
  subject?: string;
  summary?: string;
  occurred_at?: string | null;
  person_id?: string | null;
  household_id?: string | null;
  participant_person_ids?: string[];
}

export interface ScheduledJob {
  id: string;
  workspace_id: string;
  card_draft_id: string | null;
  person_id: string | null;
  household_id: string | null;
  slug: string;
  status: string;
  send_at: string | null;
  sending_started_at: string | null;
  sent_at: string | null;
  cancelled_at: string | null;
  template: string;
  from_email: string;
  from_name: string;
  to_addr: string;
  bcc: string[];
  subject: string;
  is_test: boolean;
  eml_blob_key: string | null;
  sent_eml_blob_key: string | null;
  error: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface SentMessage {
  id: string;
  workspace_id: string;
  card_draft_id: string | null;
  scheduled_job_id: string | null;
  person_id: string | null;
  household_id: string | null;
  slug: string;
  template: string;
  from_email: string;
  to_addr: string;
  bcc: string[];
  subject: string;
  is_test: boolean;
  status: string;
  eml_blob_key: string | null;
  archive_warning: string | null;
  error: string | null;
  sent_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface SendOrSchedulePayload {
  draft_id?: string | null;
  person_id?: string | null;
  household_id?: string | null;
  signer_group_id?: string | null;
  photo_media_asset_id?: string | null;
  photo_layout?: PhotoLayout;
  photo_caption?: string;
  omit_private_footer?: boolean;
  mode?: "live" | "test";
  send_at?: string | null;
  to?: string | null;
  to_addrs?: string[] | null;
  bcc?: string[] | string | null;
  from_email?: string | null;
  from_name?: string | null;
  note?: {
    slug?: string;
    template?: string;
    signer_group_id?: string | null;
    photo_media_asset_id?: string | null;
    photo_layout?: PhotoLayout;
    photo_caption?: string;
    subject?: string;
    title?: string;
    subtitle?: string;
    salutation?: string;
    paragraphs?: string[];
    closing?: string;
    include_signature_image?: boolean;
    footer_style?: string;
  };
}

export interface PreviewResponse {
  html: string;
  text: string;
}

export interface XlsxImportStats {
  contacts_imported?: number;
  contacts_updated?: number;
  directory_imported?: number;
  people_created?: number;
  people_updated?: number;
  directory_created?: number;
  [key: string]: unknown;
}

export type StudioViewId =
  | "today"
  | "people"
  | "directory"
  | "households"
  | "campaigns"
  | "composer"
  | "signers"
  | "timeline"
  | "settings";
