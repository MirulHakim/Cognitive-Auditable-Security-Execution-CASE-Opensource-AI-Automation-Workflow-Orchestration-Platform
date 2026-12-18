/* Shapes returned by the unified CASE FastAPI backend. */

export type StepType =
  | "review"
  | "validation"
  /** Display-only pseudo-step for the two fixed engine gates; never a template step. */
  | "approval"
  | "intake"
  | "document"
  | "notification"
  | "trigger_webhook"
  | "trigger_cron"
  | "trigger_email"
  | "trigger_telegram"
  | "llm_agent"
  | "agent_react"
  | "logic_condition"
  | "http_request"
  | "document_reader"
  | "db_query"
  | "gmail"
  | "telegram";

/**
 * Optional flags from `GET /api/nodes`. An older server omits `capabilities`
 * entirely, so every reader must default to `false` instead of assuming the
 * key exists.
 */
export interface NodeCapabilities {
  /** Selection conditions are enforced by the matching layer. */
  selectionConditions: boolean;
  /**
   * The server has selection conditions switched on in configuration, but
   * nothing enforces them yet. Never use this to hide the warning.
   */
  selectionConditionsConfigured: boolean;
  /**
   * Execution branching (IF/ELSE TRUE, FALSE and join routes) is enforced by
   * the engine. Older servers omit it, so readers default it to `false`.
   */
  branchConditions: boolean;
}

/** File kinds an intake step may require. */
export type FileType = "pdf" | "docx" | "xlsx" | "txt" | "csv" | "jpg" | "jpeg" | "png";
export type Origin = "MANUAL" | "AI_DRAFTED";
export type ReviewStatus = "PENDING" | "APPROVED" | "REJECTED";
export type Role = "admin" | "operator" | "auditor";

/** The UI groups roles into three labels; staff == operator. */
export type UiRole = "admin" | "staff" | "auditor";

/**
 * Directory lifecycle. `pending` is an invitation that has not been accepted
 * yet; `revoked` is kept for history and filtered out of the roster.
 */
export type MemberStatus = "active" | "pending" | "revoked";

export interface Member {
  id: string;
  displayName: string;
  email: string;
  role: Role;
  revokedAt: string | null;
  /**
   * Section keys whose first-time walkthrough this account already finished or
   * skipped. Stored per operator, so it survives browsers and restarts.
   */
  completedTutorials?: string[];
  /** Added by the gateway's merged directory response. */
  status?: MemberStatus;
  isPending?: boolean;
  invitationId?: string;
  invitedBy?: string | null;
  invitedAt?: string;
  expiresAt?: string;
}

/** A row from the gateway's `auth_invitations` table. */
export interface Invitation {
  invitationId: string;
  email: string;
  role: Exclude<Role, "admin">;
  invitedBy: string | null;
  createdAt: string;
  expiresAt: string;
  consumedAt: string | null;
  acceptedOperatorId: string | null;
  revokedAt: string | null;
  status: "PENDING" | "ACCEPTED" | "EXPIRED" | "REVOKED";
}

/** Admin withdrawal result: the invitation stays on record as REVOKED. */
export interface WithdrawInvitationResult {
  withdrawn: true;
  invitation: Invitation;
}

/** `POST /api/invitations` — SMTP is the only transport; DEV_LOG is local. */
export interface InviteMemberResult {
  invitation: Invitation;
  delivery: "SENT" | "FAILED";
  channel: "SMTP" | "DEV_LOG";
}

export interface Me {
  operator: Member;
  permissions: string[];
}

/** `GET /api/setup/status` — booleans and labels only, never a secret. */
export interface SetupStatus {
  setupCompleted: boolean;
  /** Valid UUID used by the audit module; the name is the human label. */
  workspaceId: string;
  workspaceName: string;
  ollamaBaseUrl: string;
  ollamaModel: string;
  ollamaHasToken: boolean;
  smtpConfigured: boolean;
  smtpUserMasked: string | null;
}

/** `POST /api/setup/test-ollama` — `/api/tags` succeeded. */
export interface OllamaTestResult {
  ok: true;
  models: string[];
}

export interface SetupCompleteInput {
  workspaceName: string;
  ollamaBaseUrl: string;
  ollamaModel: string;
  ollamaApiKey?: string;
  smtpUser?: string;
  smtpAppPassword?: string;
  skipSmtp?: boolean;
}

export interface WorkspaceSettingsInput {
  workspaceName?: string;
  ollamaBaseUrl?: string;
  ollamaModel?: string;
  ollamaApiKey?: string;
  smtpUser?: string;
  smtpAppPassword?: string;
}

/** Persisted per account; null means the member never chose a theme. */
export type ThemePreference = "light" | "dark" | "system";

/** `GET/PATCH /api/users/me` — the gateway's editable profile. */
export interface Profile {
  id: string;
  displayName: string;
  email: string;
  role: Role;
  contactNumber: string | null;
  themePreference: ThemePreference | null;
}

export interface ProfileResult {
  profile: Profile;
}

export interface ThemePreferenceResult {
  themePreference: ThemePreference;
  /** False when the member has no Google link yet; the browser cache still applies. */
  persisted: boolean;
}

/**
 * Live presence, derived from `auth_accounts.last_seen_at` by the gateway.
 * `online` is the field a status dot should use; it is recalculated on every
 * read, so a closed laptop turns offline without any explicit event.
 */
export interface PresenceMember {
  operatorId: string;
  displayName: string;
  role: Role;
  online: boolean;
  lastSeenAt: string | null;
  lastSeenSecondsAgo: number | null;
  isOnline: boolean;
}

export interface PresenceSnapshot {
  generatedAt: string;
  offlineAfterSeconds: number;
  heartbeatEverySeconds: number;
  members: PresenceMember[];
}

/** "Personal Integrations" vault. Status only — the server never sends the secret. */
export type VaultProvider = "telegram" | "gmail";

/** Result of the server's live check of a stored credential. */
export type VaultConnectionState = "OK" | "MISSING" | "REJECTED" | "UNREACHABLE";

/** Verified private Telegram account linked to the signed-in operator. */
export interface TelegramLinkStatus {
  linked: boolean;
  username: string | null;
  botUsername?: string | null;
  linkedAt?: string | null;
  updatedAt?: string | null;
}

/** Single-use, expiring Telegram deep link for connecting a private account. */
export interface TelegramDeepLink {
  botUsername: string;
  deepLink: string;
  expiresAt: string;
  expiresInSeconds: number;
}

/** Safe provider metadata: a connection flag, a verified label, a timestamp. */
export interface VaultConnection {
  connected: boolean;
  /** @bot_username or a masked address; never the credential. */
  label: string | null;
  updatedAt: string | null;
  /**
   * Cached live check of the saved credential for the connected provider.
   * Absent when nothing is stored, on an older server, or in simulated mode.
   * `REJECTED` means the provider no longer accepts the credential;
   * `UNREACHABLE` means the check could not run.
   */
  state?: VaultConnectionState;
  /** Telegram only: the linked private recipient account, never its numeric id. */
  link?: TelegramLinkStatus | null;
}

export type VaultStatus = Record<VaultProvider, VaultConnection>;

export interface VaultConnectResult {
  provider: VaultProvider;
  connected: true;
  label: string | null;
  updatedAt: string;
}

export interface VaultDisconnectResult {
  provider: VaultProvider;
  connected: false;
  /** False when there was nothing connected (idempotent disconnect). */
  deleted: boolean;
}

export interface HeartbeatResult {
  online: boolean;
  lastSeenAt: string;
  heartbeatEverySeconds: number;
  offlineAfterSeconds: number;
}

/** Result of the gateway's hard delete: the account is gone, not disabled. */
export interface HardRevokeResult {
  revoked: true;
  operatorId: string;
  deleted: {
    accounts: number;
    refreshTokens: number;
    invitationsUnlinked: number;
  };
}

export interface WorkflowStep {
  id: string;
  name: string;
  type: StepType;
  description: string;
  assignedRole?: string;
  channel?: string;
  /** intake only — which uploads the step accepts. */
  acceptedFileTypes?: FileType[];
  /** intake only — what the AI should read from the upload. */
  instruction?: string;
  /** Per-node settings. The graph editor also keeps its outgoing wires here. */
  config?: Record<string, unknown>;
  /** Canvas arrangement from the step editor; execution order stays array order. */
  position?: { x: number; y: number };
}

export interface Review {
  reviewId: string;
  templateId: string;
  status: ReviewStatus;
  reviewedBy: string | null;
  comments: string | null;
  createdAt: string;
}

export interface Template {
  templateId: string;
  /** Stable logical workflow identity shared by every version of it. */
  lineageId: string;
  name: string;
  /** C4.2: what this workflow is designed to accomplish. Optional. */
  purpose?: string | null;
  version: number;
  steps: WorkflowStep[];
  origin: Origin;
  isActive: boolean;
  createdBy: string | null;
  createdAt: string;
  updatedAt: string;
  reviewStatus: ReviewStatus;
  reviewedBy: string | null;
  reviewComments: string | null;
  reviewedAt: string | null;
  reviews?: Review[];
  /** Canonical SHA-256 of the executable steps (canvas position excluded). */
  templateHash?: string | null;
  /** D6: the approved version this draft was based on, when it is a new version. */
  basedOnVersion?: number | null;
  /** Set when the workflow was archived; archived workflows cannot run or be edited. */
  archivedAt?: string | null;
  archivedBy?: string | null;
}

export type InstanceStatus =
  | "RUNNING"
  | "PAUSED"
  | "COMPLETED"
  | "REJECTED"
  | "CANCELLED"
  | "FAILED";
export type StepRunStatus = "COMPLETED" | "APPROVED" | "REJECTED" | "SIMULATED" | "FAILED";

export interface WorkflowInstance {
  instanceId: string;
  /** Live template reference; null after a permanent template delete. */
  templateId: string | null;
  /** Original version id, kept after the template row is removed. */
  historicalTemplateId?: string | null;
  /** Original logical workflow id, kept after the template row is removed. */
  templateLineageId?: string | null;
  templateName: string;
  templateVersion: number;
  steps: WorkflowStep[];
  status: InstanceStatus;
  currentStep: string | null;
  cursorIndex: number;
  /** JSON case fields; structured internal keys may be present at runtime. */
  input: Record<string, unknown>;
  createdBy: string | null;
  createdAt: string;
  updatedAt: string;
  /** Edits made to this run's steps at Gate 1; 0 (or absent) = as instantiated. */
  workingCopyRevision?: number;
}

export interface StepRun {
  runId: string;
  instanceId: string;
  stepId: string;
  stepType: StepType;
  status: StepRunStatus;
  performedBy: string | null;
  result: Record<string, unknown>;
  startedAt: string;
  finishedAt: string;
}

/* ---------------- documents library ---------------- */

export type DocumentFormat =
  | "DOCX"
  | "XLSX"
  | "PDF"
  | "JSON"
  | "HTML"
  | "CSV"
  | "PPTX";
export type DocumentScope = "WORKSPACE" | "PERSONAL";

export interface DocumentPlaceholder {
  key: string;
  label: string;
  type: string;
  hint: string;
}

export interface DocumentLoop {
  name: string;
  item: string;
  fields: DocumentPlaceholder[];
}

export interface DocumentTemplate {
  id: string;
  kind: "template";
  name: string;
  description: string | null;
  scope: DocumentScope;
  format: DocumentFormat;
  sizeBytes: number;
  originalFilename: string | null;
  placeholders: DocumentPlaceholder[];
  loops: DocumentLoop[];
  placeholderCount: number;
  hasLayoutBlueprint: boolean;
  createdBy: string | null;
  createdAt: string;
}

export interface GeneratedDocument {
  id: string;
  kind: "generated";
  name: string;
  scope: DocumentScope;
  format: DocumentFormat;
  mimeType: string;
  sizeBytes: number;
  templateId: string | null;
  templateName: string | null;
  workflowInstanceId: string | null;
  createdBy: string | null;
  createdAt: string;
}

/** Readable text of a generated document, shown in the library preview. */
export interface GeneratedDocumentPreview {
  documentId: string;
  name: string | null;
  format: DocumentFormat;
  text: string;
  truncated: boolean;
}

/** Readable text of an uploaded template, with its placeholders visible. */
export interface DocumentTemplatePreview {
  templateId: string;
  name: string | null;
  format: DocumentFormat;
  scope: DocumentScope;
  sizeBytes: number;
  text: string;
  truncated: boolean;
}

export interface DocumentsResponse {
  workspaceTemplates: DocumentTemplate[];
  personalTemplates: DocumentTemplate[];
  workspaceGenerated: GeneratedDocument[];
  personalGenerated: GeneratedDocument[];
  canManageWorkspace: boolean;
}

/** A document uploaded while configuring a terminal Gmail/Telegram send. */
export interface WorkflowAttachment {
  id: string;
  name: string;
  mimeType: string;
  bytes: number;
}

/** Gate 2: where each terminal step will send once the reviewer approves. */
export interface DeliveryPreview {
  /** The terminal step this delivery belongs to; the reviewer's choice is sent back under it. */
  stepId?: string;
  channel: "GMAIL" | "TELEGRAM";
  mode: "manual" | "ai";
  resolved: boolean;
  /** What the send will use if the reviewer keeps the AI or configured choice. */
  suggestedRecipient?: string;
  recipient?: string;
  subject?: string;
  bodyPreview?: string;
  attachments?: string[];
  workflowDeliverables?: string[];
  /** What the reviewer is approving: text, a document, or both. */
  deliveryType?: string;
  /** EMAIL for Gmail, NUMERIC or USERNAME for Telegram. */
  destinationType?: string;
  /** Telegram chat information returned by getChat, when checked. */
  resolvedDestination?: {
    id?: string;
    type?: string;
    username?: string;
  } | null;
  executionId?: string;
  templateId?: string;
  /**
   * Gate 2 preview only: whether the resolved destination passes the same
   * whitelist check the approval runs. Absent on an older server or when the
   * destination could not be resolved.
   */
  allowed?: boolean;
  /** Why a destination is not allowed, e.g. BLOCKED_NOT_WHITELISTED. */
  reasonCode?: string | null;
  error?: string;
}

/**
 * Why the AI chose this run's template. Stored on the run, never in the audit
 * log. `confidence` is a decimal string such as "0.87".
 */
export interface AiDecision {
  confidence: string;
  explanation: string | null;
  intentLabel: string | null;
  /** "LLM" when the model chose; "TOKENS" for the keyword fallback. */
  method: string | null;
  /**
   * Which score `confidence` is. "MODEL_ESTIMATE" is the model's own answer and
   * is not calibrated. "LEXICAL_SIMILARITY" is word overlap with the template,
   * also not a probability. "MATCHING_EVIDENCE" is a score built from template
   * fit, matched terms and the lead over the next best workflow; it is not a
   * calibrated probability either. Older runs have no basis; the method decides.
   */
  confidenceBasis?: "MODEL_ESTIMATE" | "LEXICAL_SIMILARITY" | "MATCHING_EVIDENCE" | null;
  modelConfidence?: string | null;
  lexicalSimilarity?: string | null;
  /** How many request terms also occur in the template's own steps/settings. */
  matchedTerms?: number | null;
  /**
   * Lead of the chosen template over the next best candidate. Negative when the
   * next best candidate has more word overlap. Set only with a
   * "MATCHING_EVIDENCE" score.
   */
  scoreMargin?: string | null;
  /** Nearest other active workflow on word overlap. Display only. */
  marginCompetitorId?: string | null;
  marginCompetitorName?: string | null;
  /** Word-overlap score of the nearest other workflow, as a decimal string. */
  marginCompetitorScore?: string | null;
  /** How many more workflows tie at the same two-decimal score. */
  marginTiedOthers?: number | null;
  ambiguous?: boolean;
  /**
   * Why matching refused: NO_CONFIDENT_MATCH, BELOW_THRESHOLD,
   * NO_TOKEN_GROUNDING or AMBIGUOUS_MATCH. Null for an accepted match.
   */
  reasonCode?: string | null;
  /**
   * Set only when keyword matching chose because the model call failed (for
   * example OLLAMA_UNAVAILABLE or OLLAMA_TIMEOUT). Null when the AI answered.
   */
  fallbackReason?: string | null;
  /**
   * True when no approved template fitted and the AI drafted this one. Then
   * `confidence` is how sure the AI was that nothing fits (not shown as a match
   * score), `explanation` says why the draft fits, and `noMatchExplanation`
   * says why nothing existing did.
   */
  drafted?: boolean;
  noMatchExplanation?: string | null;
  draftName?: string | null;
  /** Drafts only: what the AI thinks the request does not say. */
  missingDetails?: string[];
  /** Drafts only: what the AI would ask the sender. */
  clarificationQuestion?: string | null;
}

/** Gate 2 preview: the sender's delivery credential, proved by the vault. */
export type DeliveryAccountState = VaultConnectionState;

export interface DeliveryAccount {
  channel: "GMAIL" | "TELEGRAM";
  /** API name kept in step with the server's ConnectionCheck values. */
  state: DeliveryAccountState;
}

export interface PendingApproval {
  kind: "approval";
  instanceId: string;
  stepNumber: number;
  totalSteps: number;
  step: WorkflowStep;
  /** Only on Gate 2: one row per terminal send in this workflow. */
  deliveries?: DeliveryPreview[];
  /**
   * Only on Gate 2 with a Gmail send: the account state the approval will use.
   * Absent on an older server, without a caller, or in simulated mode.
   */
  account?: DeliveryAccount;
  /**
   * Only on Gate 2 with a Telegram send: the bot connection state the approval
   * will use. Absent on an older server, without a caller, or in simulated mode.
   */
  telegramAccount?: DeliveryAccount;
  /** Only on Gate 1 of a run the AI started from a request. */
  aiDecision?: AiDecision;
}

/** A run paused at an intake step: it needs a readable PDF/JPG to continue. */
export interface PendingIntake {
  kind: "intake";
  instanceId: string;
  stepNumber: number;
  totalSteps: number;
  step: WorkflowStep;
  acceptedFileTypes: string[];
  instruction: string | null;
}

export type PendingGate = PendingApproval | PendingIntake;

export type ProvenanceStatus = "SEALED" | "FAILED" | "UNKNOWN";

/**
 * Seal state of a run. `SEALED` means the Audit module wrote the provenance
 * record; `FAILED` means sealing was retried and did not succeed — the run's own
 * outcome never changes because of it; `UNKNOWN` means this process has no seal
 * result (the run is still open, or another process sealed it).
 */
export interface WorkflowProvenance {
  status: ProvenanceStatus;
  /** 1-based seal attempt that succeeded; present when SEALED. */
  attempts?: number;
  /** Audit's provenance record id; present when SEALED. */
  provenanceId?: string | null;
  /** Exception class name; present when FAILED. */
  error?: string;
  /** Human-readable explanation carried by FAILED and UNKNOWN. */
  detail?: string;
}

export interface InstanceDetail {
  instance: WorkflowInstance;
  stepRuns: StepRun[];
  /** Either gate a PAUSED run is waiting on, or null. */
  pendingApproval: PendingGate | null;
  /** Audit's seal result for this run; UNKNOWN while it is still open. */
  provenance: WorkflowProvenance;
}

/* ---------------- audit trail ---------------- */

export type AuditOutcome = "SUCCESS" | "FAILURE" | "PENDING";

export interface AuditEvent {
  id: string;
  sequence: number;
  recordedAt: string;
  actorId: string;
  actorRole: "admin" | "operator" | "auditor" | "system" | "ai";
  action: string;
  targetType: string;
  targetId: string;
  outcome: AuditOutcome;
  details: Record<string, unknown>;
  prevHash: string;
  hash: string;
  /** The job (workflow run) this event belongs to; null for a single event. */
  executionId: string | null;
  /** Channel the event came from, e.g. WEB_APP, TELEGRAM, GMAIL, SYSTEM. */
  source: string;
}

/** Lineage status of one job, from the last verify-lineage run recorded in the chain. */
export type AuditIntegrity = "NOT_SEALED" | "NOT_VERIFIED" | "LINEAGE_VALID" | "LINEAGE_INVALID";

/** Objective → Decision → Approval → Result, read from the job's sealed provenance record. */
export interface AuditLineageSummary {
  objective: string;
  decision: string;
  approvals: string[];
  result: string;
}

/** One job (one execution_id) in the audit trail: GET /api/v1/audit/executions. */
export interface AuditExecution {
  executionId: string;
  eventCount: number;
  firstEventAt: string;
  lastEventAt: string;
  lastAction: string;
  provenanceId: string | null;
  /** Null until the job is closed and sealed. */
  summary: AuditLineageSummary | null;
  integrity: AuditIntegrity;
  lastLineageCheckAt: string | null;
}

/** The seal of a closed job: the two hashes that protect its provenance record. */
export interface AuditSeal {
  provenanceId: string;
  lineageHash: string;
  recordHash: string;
  sealedAt: string;
  eventCount: number;
}

export interface AuditExecutionDetail {
  execution: AuditExecution;
  /** Every event of the job, oldest first. */
  events: AuditEvent[];
  seal: AuditSeal | null;
}

export interface AuditLineageProblem {
  reason: string;
  seq: number | null;
  detail: string | null;
}

/** Result of POST /api/v1/audit/executions/{id}/verify-lineage. */
export interface AuditLineageResult {
  valid: boolean;
  eventsChecked: number;
  problems: AuditLineageProblem[];
  verifiedAt: string;
}

export interface AuditPage {
  events: AuditEvent[];
  total: number;
  limit: number;
  offset: number;
}

export interface AuditVerification {
  verified: boolean;
  checked: number;
  brokenAt: number | null;
  checkedAt: string;
  headHash: string;
}

/* ---------------- layered ingress whitelist ---------------- */

export type WhitelistScope = "WORKSPACE" | "PERSONAL";
export type WhitelistChannel = "GMAIL" | "TELEGRAM";
export type WhitelistMatchType = "EXACT" | "DOMAIN";

export interface WhitelistEntry {
  id: string;
  scope: WhitelistScope;
  channel: WhitelistChannel;
  matchType: WhitelistMatchType;
  /** Normalised email, @domain or Telegram id/handle. */
  identifier: string;
  label: string | null;
  createdBy: string;
  createdAt: string;
}

export interface WhitelistListResult {
  workspaceEntries: WhitelistEntry[];
  personalEntries: WhitelistEntry[];
  /** True only for ADMINs; the server re-checks every mutation. */
  canManageWorkspace: boolean;
}

export interface WhitelistEntryInput {
  scope: WhitelistScope;
  channel: WhitelistChannel;
  matchType: WhitelistMatchType;
  identifier: string;
  label?: string;
}

export interface IngressTestResult {
  allowed: boolean;
  matchedScope: WhitelistScope | null;
  matchedEntryId: string | null;
  reasonCode: string;
}

/* ---------------- ingress listener health ---------------- */

export type IngressChannel = "GMAIL" | "TELEGRAM";

/**
 * Stored listener state. `DISABLED` is reported when automated intake is off;
 * it is not a stored state. `IDLE` means polling works and nothing arrived.
 */
export type IngressListenerState =
  | "IDLE"
  | "ACTIVE"
  | "ERROR"
  | "UNAUTHORIZED"
  | "CONFLICT"
  | "DISCONNECTED"
  | "DISABLED";

/** Claim counts per channel. No identity, sender or message content. */
export interface IngressQueueCounts {
  /** Messages claimed by a worker and not finished yet. */
  claimed: number;
  /** Messages whose last attempt failed and may be retried. */
  failed: number;
  /** Messages that used all attempts; a human must look at them. */
  deadLetter: number;
}

export interface IngressListenerStatus {
  channel: IngressChannel;
  /** Human label, e.g. "Gmail". */
  label: string;
  state: IngressListenerState;
  /** The server decides this: IDLE with a fresh poll is healthy. */
  healthy: boolean;
  /** Healthy state but no poll for three intervals. */
  stale: boolean;
  connected: boolean;
  pollIntervalSeconds: number;
  lastPollAt: string | null;
  lastSuccessAt: string | null;
  /** Error code only, never the provider's error message. */
  lastErrorCode: string | null;
  lastErrorAt: string | null;
  queue: IngressQueueCounts;
}

/** Tuning values the server applies to leases and claim retries. */
export interface IngressReliability {
  leaseSeconds: number;
  claimStaleSeconds: number;
  maxClaimAttempts: number;
  gmailAuthRequired: boolean;
}

/** Where an in-flight inbound request is, before any run exists. */
export type IngressRequestStage =
  | "CLASSIFYING"
  | "DRAFTING"
  | "STARTING_RUN"
  | "PROCESSING";

/**
 * `GET /api/ingress/requests` — one of the caller's latest inbound messages
 * and what became of it. Codes, timestamps and run ids only: no message body,
 * sender or credential.
 */
export interface IngressRequest {
  id: string;
  channel: "TELEGRAM" | "GMAIL";
  label: string;
  /** CLAIMED = still being processed. */
  status: "CLAIMED" | "COMPLETED" | "FAILED" | "DEAD_LETTER";
  stage: IngressRequestStage | null;
  /** Still CLAIMED after the worker stopped waiting; retried at `retryAt`. */
  stalled: boolean;
  retryAt: string | null;
  attempts: number;
  /** HANDLED (a run started), NO_MATCH, or a block/standardization code. */
  outcome: string | null;
  error: string | null;
  executionIds: string[];
  intentLabel: string | null;
  /**
   * Why matching refused: NO_CONFIDENT_MATCH, BELOW_THRESHOLD,
   * NO_TOKEN_GROUNDING or AMBIGUOUS_MATCH. Null on an old claim or a match.
   */
  reasonCode?: string | null;
  receivedAt: string;
  updatedAt: string;
  completedAt: string | null;
}

/**
 * `GET /api/ingress/status` — health of the caller's own listeners. Personal
 * and session-scoped: a proxy must not cache it.
 */
export interface IngressStatus {
  enabled: boolean;
  listeners: IngressListenerStatus[];
  reliability: IngressReliability;
  checkedAt: string;
}

export interface ApiErrorDetails {
  structural?: { path: string; message: string; code: string }[];
  businessRules?: { rule: string; message: string; stepId?: string }[];
  reviewStatus?: ReviewStatus;
  /** ACL permission the caller lacks; the gateway sends this key. */
  permission?: string;
  /** The whitelist module's own key for the same permission. */
  requiredPermission?: string;
  reason?: string;
  instanceStatus?: InstanceStatus;
}
