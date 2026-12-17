import type {
  ApiErrorDetails,
  AuditEvent,
  AuditExecution,
  AuditExecutionDetail,
  AuditIntegrity,
  AuditLineageResult,
  AuditPage,
  AuditOutcome,
  AuditVerification,
  DocumentScope,
  DocumentTemplate,
  DocumentTemplatePreview,
  DocumentsResponse,
  GeneratedDocument,
  GeneratedDocumentPreview,
  HardRevokeResult,
  HeartbeatResult,
  IngressRequest,
  IngressStatus,
  IngressTestResult,
  InstanceDetail,
  InviteMemberResult,
  Me,
  Member,
  PresenceSnapshot,
  ProfileResult,
  OllamaTestResult,
  SetupCompleteInput,
  SetupStatus,
  Template,
  TelegramDeepLink,
  ThemePreference,
  ThemePreferenceResult,
  VaultConnectResult,
  VaultDisconnectResult,
  VaultProvider,
  VaultStatus,
  WhitelistEntry,
  WhitelistEntryInput,
  WhitelistListResult,
  WorkspaceSettingsInput,
  WithdrawInvitationResult,
  WorkflowAttachment,
  WorkflowInstance,
  WorkflowStep,
} from "./types";

/**
 * Same-origin by default: the Vite dev server proxies `/api` to the workflow
 * API (see vite.config.ts). Set VITE_API_BASE to call a different origin.
 */
const BASE = (import.meta.env.VITE_API_BASE as string | undefined) ?? "";

/**
 * Identity lives only in the gateway's HttpOnly cookies. Every request below
 * sends them with `credentials: "include"`; the Workflow API never receives a
 * user-supplied identity header, because the backend would not trust one.
 */

/**
 * Google sign-in is a full-page navigation: the gateway sets HttpOnly cookies
 * and redirects back to the dashboard. No token ever reaches JavaScript.
 */
export function startGoogleSignIn(): void {
  window.location.assign(`${BASE}/api/auth/google/start`);
}

/** Non-secret provider flags. Lets the login screen hide Google when unset. */
export function getAuthConfig(): Promise<{ googleConfigured: boolean }> {
  return request<{ googleConfigured: boolean }>("/api/auth/config");
}

let refreshInFlight: Promise<boolean> | null = null;

/**
 * Exchanges the rotating refresh cookie for a fresh access cookie. Concurrent
 * 401s share one request so they cannot rotate the token twice (which the
 * gateway treats as replay and would reject).
 */
export function refreshSession(): Promise<boolean> {
  if (!refreshInFlight) {
    refreshInFlight = fetch(`${BASE}/api/auth/refresh`, {
      method: "POST",
      credentials: "include",
    })
      .then((response) => response.ok)
      .catch(() => false)
      .finally(() => {
        refreshInFlight = null;
      });
  }
  return refreshInFlight;
}

/** Revokes the refresh token server-side; JWT cookies are cleared by the response. */
export async function signOutSession(): Promise<void> {
  await fetch(`${BASE}/api/auth/logout`, {
    method: "POST",
    credentials: "include",
  }).catch(() => undefined);
}

/** The gateway's `{ error: { code, message, details } }` envelope. */
interface ApiErrorEnvelope {
  error?: {
    code?: string;
    message?: string;
    details?: ApiErrorDetails;
  };
}

/**
 * Reads a JSON body without assuming every response is JSON. A proxy's HTML
 * error page, a plain-text gateway failure or an empty body must not turn into
 * a SyntaxError that hides the real HTTP status.
 */
async function readResponseBody<T>(response: Response): Promise<T | null> {
  const text = await response.text();
  if (!text.trim()) return null;
  try {
    return JSON.parse(text) as T;
  } catch {
    return null;
  }
}

/** Error carrying the server's structured payload so the UI can render it. */
export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: ApiErrorDetails;

  constructor(status: number, code: string, message: string, details: ApiErrorDetails) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

/** Human-readable message for anything thrown by the client. */
export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof Error) return error.message;
  return "Something went wrong.";
}

async function request<T>(
  path: string,
  init: RequestInit = {},
  allowRefresh = true,
  timeoutMs?: number,
): Promise<T> {
  const headers: Record<string, string> = {
    "content-type": "application/json",
    ...((init.headers as Record<string, string> | undefined) ?? {}),
  };

  // A slow AI call must not leave the UI waiting forever. The timer aborts the
  // fetch and the caller gets a clear, retryable error instead of a spinner.
  const controller = timeoutMs ? new AbortController() : null;
  const timer = controller
    ? setTimeout(() => controller.abort(), timeoutMs)
    : null;
  // The timer stays armed until the body has been read. Clearing it when the
  // headers arrive would leave a server that stalls mid-body running forever.
  try {
    const response = await fetch(`${BASE}${path}`, {
      ...init,
      headers,
      credentials: "include",
      signal: controller?.signal ?? init.signal,
    });

    // An expired access cookie is a normal condition: refresh once and replay
    // the same request. Auth endpoints opt out to avoid recursion. Only the
    // sign-in lifecycle opts out; Vault and presence live under /api/auth too
    // and must still recover from an expired access cookie.
    const isAuthLifecycle =
      path.startsWith("/api/auth/refresh") ||
      path.startsWith("/api/auth/google") ||
      path.startsWith("/api/auth/logout");
    if (response.status === 401 && allowRefresh && !isAuthLifecycle) {
      if (await refreshSession()) {
        return await request<T>(path, init, false, timeoutMs);
      }
    }

    const payload = await readResponseBody<ApiErrorEnvelope & T>(response);

    if (!response.ok) {
      const error = payload?.error;
      throw new ApiError(
        response.status,
        error?.code ?? "UNKNOWN",
        error?.message ?? `Request failed (${response.status}).`,
        error?.details ?? {},
      );
    }
    return payload as T;
  } catch (error) {
    // An abort caused by our own timer is a timeout, never a network failure.
    if (controller?.signal.aborted) {
      throw new ApiError(
        504,
        "REQUEST_TIMEOUT",
        "The server took too long to answer. Check that the AI service is running, then try again.",
        {},
      );
    }
    throw error;
  } finally {
    if (timer) clearTimeout(timer);
  }
}

/* ---------------- session & members ---------------- */

export function getMe(): Promise<Me> {
  return request<Me>("/api/operators/me");
}

/**
 * Remember that this account finished or skipped a section's walkthrough.
 * Idempotent server-side, so a retry after a dropped response is safe.
 */
export function completeTutorial(
  section: string,
): Promise<{ completedTutorials: string[] }> {
  return request<{ completedTutorials: string[] }>("/api/auth/tutorials/complete", {
    method: "POST",
    body: JSON.stringify({ section }),
  });
}

/**
 * The gateway's merged directory: legacy members plus pending invitations.
 * Pending rows are admin-only and carry `status: "pending"`.
 */
export async function listMembers(): Promise<Member[]> {
  const payload = await request<{ operators: Member[] }>("/api/operators");
  return payload.operators;
}

/**
 * Admin only: create an invitation in the gateway and send the magic link from
 * the CASE system mailbox. This replaces the legacy whitelist POST: the person
 * is not a member until they accept and a real `operators` row is created.
 *
 * The gateway schema is strict — extra keys (for example displayName) are a 400.
 */
export function inviteMember(body: {
  email: string;
  role: "operator" | "auditor";
}): Promise<InviteMemberResult> {
  return request<InviteMemberResult>("/api/invitations", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/** Admin only: remove access (soft delete; history is kept). */
export async function revokeMember(id: string): Promise<Member> {
  const payload = await request<{ operator: Member }>(
    `/api/operators/${encodeURIComponent(id)}`,
    { method: "DELETE" },
  );
  return payload.operator;
}

/**
 * Admin only: permanently deletes the member (operators row, Google link,
 * refresh tokens). Active JWTs die on their next request; the person can only
 * return through a brand-new invitation.
 */
export function deleteMember(id: string): Promise<HardRevokeResult> {
  return request<HardRevokeResult>(
    `/api/auth/operators/${encodeURIComponent(id)}`,
    { method: "DELETE" },
  );
}

/**
 * Admin only: withdraw a pending invitation. The magic link stops working the
 * moment this succeeds; the row is kept as REVOKED for the audit trail.
 */
export function withdrawInvitation(
  invitationId: string,
): Promise<WithdrawInvitationResult> {
  return request<WithdrawInvitationResult>(
    `/api/invitations/${encodeURIComponent(invitationId)}`,
    { method: "DELETE" },
  );
}

/* ---------------- profile ---------------- */

export function getProfile(): Promise<ProfileResult> {
  return request<ProfileResult>("/api/users/me");
}

/** Display name and contact number; the email stays Google-managed. */
export function updateProfile(body: {
  displayName?: string;
  contactNumber?: string | null;
}): Promise<ProfileResult> {
  return request<ProfileResult>("/api/users/me", {
    method: "PATCH",
    body: JSON.stringify(body),
  });
}

/** Account-scoped theme choice, applied on the next sign-in from any device. */
export function saveThemePreference(
  theme: ThemePreference,
): Promise<ThemePreferenceResult> {
  return request<ThemePreferenceResult>("/api/users/me/preferences", {
    method: "PATCH",
    body: JSON.stringify({ theme }),
  });
}

/* ---------------- personal integration vault ---------------- */

/**
 * Connection status for the signed-in member. The response is booleans only:
 * neither the token nor its ciphertext is ever sent to the browser.
 */
export function getVaultStatus(): Promise<VaultStatus> {
  return request<VaultStatus>("/api/auth/vault");
}

/**
 * Verifies the credential upstream, then seals it server-side and rotates any
 * existing one. Gmail also needs the mailbox address to run the SMTP handshake.
 */
export function connectVaultSecret(
  provider: VaultProvider,
  token: string,
  email?: string,
): Promise<VaultConnectResult> {
  const body = email ? { token, email } : { token };
  return request<VaultConnectResult>(
    `/api/auth/vault/${encodeURIComponent(provider)}`,
    { method: "POST", body: JSON.stringify(body) },
  );
}

/** Removes the member's secret for one provider. Safe to call twice. */
export function disconnectVaultSecret(
  provider: VaultProvider,
): Promise<VaultDisconnectResult> {
  return request<VaultDisconnectResult>(
    `/api/auth/vault/${encodeURIComponent(provider)}`,
    { method: "DELETE" },
  );
}

/** Creates a single-use, expiring deep link to the member's connected CASE bot. */
export function createTelegramLink(): Promise<TelegramDeepLink> {
  return request<TelegramDeepLink>("/api/auth/telegram/link", {
    method: "POST",
  });
}

/** Revokes the member's linked private Telegram account and pending links. */
export function unlinkTelegramAccount(): Promise<{ linked: false; deleted: boolean }> {
  return request<{ linked: false; deleted: boolean }>("/api/auth/telegram/link", {
    method: "DELETE",
  });
}

/* ---------------- ingress listener health ---------------- */

/**
 * Health of the caller's own Gmail and Telegram listeners. Read-only: states,
 * timestamps, error codes and queue counts only — never a credential or a
 * message. Scoped to the signed-in operator, so it is never cached.
 */
export function getIngressStatus(): Promise<IngressStatus> {
  return request<IngressStatus>("/api/ingress/status");
}

/**
 * The caller's latest inbound messages, including ones still being classified
 * or drafted and ones that ended without a run. No message content.
 */
export async function listIngressRequests(): Promise<IngressRequest[]> {
  const payload = await request<{ requests: IngressRequest[] }>("/api/ingress/requests");
  return payload.requests;
}

/* ---------------- layered ingress whitelist ---------------- */

/** Workspace rules plus only the caller's own personal rules. */
export function listWhitelist(): Promise<WhitelistListResult> {
  return request<WhitelistListResult>("/api/whitelist");
}

/** WORKSPACE scope is admin-only; the server rejects it with 403 otherwise. */
export async function createWhitelistEntry(
  body: WhitelistEntryInput,
): Promise<WhitelistEntry> {
  const payload = await request<{ entry: WhitelistEntry }>("/api/whitelist", {
    method: "POST",
    body: JSON.stringify(body),
  });
  return payload.entry;
}

export function deleteWhitelistEntry(
  id: string,
): Promise<{ deleted: true; id: string }> {
  return request<{ deleted: true; id: string }>(
    `/api/whitelist/${encodeURIComponent(id)}`,
    { method: "DELETE" },
  );
}

/** Dry-run the layered evaluator against the caller's workspace + personal rules. */
export function testWhitelistIngress(
  channel: "GMAIL" | "TELEGRAM",
  senderIdentifier: string,
): Promise<IngressTestResult> {
  return request<IngressTestResult>("/api/whitelist/test", {
    method: "POST",
    body: JSON.stringify({ channel, senderIdentifier }),
  });
}

/* ---------------- presence ---------------- */

/* ---------------- workspace setup ---------------- */

/** Safe setup snapshot: completion flag, labels, and "has secret" booleans. */
export function getSetupStatus(): Promise<SetupStatus> {
  return request<SetupStatus>("/api/setup/status");
}

/** Admin only: probe `{ollamaBaseUrl}/api/tags`; the token stays server-side. */
export function testOllama(
  ollamaBaseUrl: string,
  ollamaApiKey?: string,
): Promise<OllamaTestResult> {
  return request<OllamaTestResult>("/api/setup/test-ollama", {
    method: "POST",
    body: JSON.stringify({
      ollamaBaseUrl,
      ...(ollamaApiKey ? { ollamaApiKey } : {}),
    }),
  });
}

/**
 * Admin only: finishes the wizard. The server verifies SMTP before sealing it,
 * so a rejected mailbox returns an error and nothing is written.
 */
export function completeSetup(body: SetupCompleteInput): Promise<SetupStatus> {
  return request<SetupStatus>("/api/setup/complete", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/** Admin only: update workspace identity, Ollama or SMTP after setup. */
export function updateWorkspaceSettings(
  body: WorkspaceSettingsInput,
): Promise<SetupStatus> {
  return request<SetupStatus>("/api/setup/settings", {
    method: "PATCH",
    body: JSON.stringify(body),
  });
}

/** Every non-revoked member with an `online` flag derived from last activity. */
export function getPresence(): Promise<PresenceSnapshot> {
  return request<PresenceSnapshot>("/api/auth/presence");
}

/** Keeps the signed-in member green; the response carries the next interval. */
export function sendHeartbeat(): Promise<HeartbeatResult> {
  return request<HeartbeatResult>("/api/auth/heartbeat", { method: "POST" });
}

/** Admin only: switch a member between operator and auditor. */
export async function setMemberRole(
  id: string,
  role: "operator" | "auditor",
): Promise<Member> {
  const payload = await request<{ operator: Member }>(
    `/api/operators/${encodeURIComponent(id)}/role`,
    { method: "PATCH", body: JSON.stringify({ role }) },
  );
  return payload.operator;
}

/* ---------------- templates ---------------- */

export interface TemplateFilters {
  origin?: string;
  status?: string;
  is_active?: string;
  /** "true" lists only archived workflows; the normal list hides them. */
  archived?: string;
}

export async function listTemplates(filters: TemplateFilters = {}): Promise<Template[]> {
  const params = new URLSearchParams();
  Object.entries(filters).forEach(([key, value]) => {
    if (value) params.set(key, value);
  });
  const query = params.toString();
  const payload = await request<{ templates: Template[] }>(
    `/api/templates${query ? `?${query}` : ""}`,
  );
  return payload.templates;
}

export async function getTemplate(id: string): Promise<Template> {
  const payload = await request<{ template: Template }>(`/api/templates/${id}`);
  return payload.template;
}

/** Every version with the same name, newest first (lineage for the reviewer). */
export async function listTemplateVersions(id: string): Promise<Template[]> {
  const payload = await request<{ versions: Template[] }>(
    `/api/templates/${encodeURIComponent(id)}/versions`,
  );
  return payload.versions;
}

/**
 * D6: an approved template is never edited; a change becomes a new version.
 * The server refuses a non-approved source with 409.
 */
export async function createTemplateVersion(
  id: string,
  name?: string,
): Promise<Template> {
  const payload = await request<{ template: Template }>(
    `/api/templates/${encodeURIComponent(id)}/versions`,
    { method: "POST", body: JSON.stringify(name ? { name } : {}) },
  );
  return payload.template;
}

export async function createTemplate(body: {
  name: string;
  purpose?: string | null;
  steps: unknown[];
}): Promise<Template> {
  const payload = await request<{ template: Template }>("/api/templates", {
    method: "POST",
    body: JSON.stringify(body),
  });
  return payload.template;
}

export async function updateTemplate(
  id: string,
  body: { name?: string; purpose?: string | null; steps?: unknown[] },
): Promise<Template> {
  const payload = await request<{ template: Template }>(`/api/templates/${id}`, {
    method: "PUT",
    body: JSON.stringify(body),
  });
  return payload.template;
}

/**
 * Drafts a template from a natural-language request. When the request is too
 * vague the AI answers with a clarifying question instead of inventing a
 * workflow, so callers must handle both outcomes.
 */
export type GenerateResult =
  | { kind: "template"; template: Template }
  | { kind: "clarification"; question: string };

export async function generateTemplate(prompt: string): Promise<GenerateResult> {
  const payload = await request<
    { template: Template } | { needsClarification: true; question: string }
  >(
    "/api/templates/generate",
    { method: "POST", body: JSON.stringify({ prompt }) },
    true,
    // Generation waits for a draft call and a possible repair call (each up to
    // OLLAMA_DRAFT_TIMEOUT_MS: 120 s default, 140 s maximum) plus validation.
    // Five minutes outlasts both calls so the UI never abandons a cold draft.
    300_000,
  );

  if ("needsClarification" in payload) {
    return { kind: "clarification", question: payload.question };
  }
  return { kind: "template", template: payload.template };
}

export async function approveTemplate(id: string, comments?: string): Promise<Template> {
  const payload = await request<{ template: Template }>(
    `/api/templates/${id}/approve`,
    { method: "POST", body: JSON.stringify({ comments }) },
  );
  return payload.template;
}

export async function rejectTemplate(id: string, comments: string): Promise<Template> {
  const payload = await request<{ template: Template }>(
    `/api/templates/${id}/reject`,
    { method: "POST", body: JSON.stringify({ comments }) },
  );
  return payload.template;
}

/** Re-enable a deactivated template that is still APPROVED. */
export async function activateTemplate(id: string): Promise<Template> {
  const payload = await request<{ template: Template }>(
    `/api/templates/${id}/activate`,
    { method: "POST" },
  );
  return payload.template;
}

/**
 * Archive one workflow. The template, its versions, its runs and the audit
 * trail stay; the workflow leaves the normal list and cannot be started again.
 */
export async function archiveTemplate(id: string): Promise<Template> {
  const payload = await request<{ template: Template }>(
    `/api/templates/${encodeURIComponent(id)}/archive`,
    { method: "POST" },
  );
  return payload.template;
}

/** Soft deactivation — never a physical delete. */
export async function deactivateTemplate(id: string): Promise<Template> {
  const payload = await request<{ template: Template }>(`/api/templates/${id}`, {
    method: "DELETE",
  });
  return payload.template;
}

export interface PermanentDeleteResult {
  deleted: true;
  templateId: string;
  lineageId: string;
  versionsDeleted: number;
}

/**
 * Physically removes one workflow lineage and every version in it. Execution
 * history, Audit records and generated documents stay. The server refuses with
 * 409 while a run is active.
 */
export function permanentDeleteTemplate(id: string): Promise<PermanentDeleteResult> {
  return request<PermanentDeleteResult>(
    `/api/templates/${encodeURIComponent(id)}/permanent`,
    { method: "DELETE" },
  );
}

/* ---------------- runs ---------------- */

export interface InstanceFilters {
  status?: string;
  template_id?: string;
}

export async function listInstances(
  filters: InstanceFilters = {},
): Promise<WorkflowInstance[]> {
  const params = new URLSearchParams();
  Object.entries(filters).forEach(([key, value]) => {
    if (value) params.set(key, value);
  });
  const query = params.toString();
  const payload = await request<{ instances: WorkflowInstance[] }>(
    `/api/instances${query ? `?${query}` : ""}`,
  );
  return payload.instances;
}

export function getInstance(id: string): Promise<InstanceDetail> {
  return request<InstanceDetail>(`/api/instances/${id}`);
}

export function startInstance(body: {
  templateId: string;
  input?: Record<string, string>;
}): Promise<InstanceDetail> {
  return request<InstanceDetail>("/api/instances", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function respondInstance(
  id: string,
  body: {
    approved: boolean;
    comments?: string;
    /** Gate 2 only: step id -> the whitelisted recipient the reviewer chose. */
    deliveries?: Record<string, string>;
  },
): Promise<InstanceDetail> {
  return request<InstanceDetail>(`/api/instances/${id}/respond`, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/**
 * Edit one run's steps while it waits at Gate 1. Only this run changes; its
 * template does not. Each saved change is one working-copy revision.
 */
export function updateInstanceSteps(
  id: string,
  steps: WorkflowStep[],
): Promise<InstanceDetail> {
  return request<InstanceDetail>(`/api/instances/${encodeURIComponent(id)}/steps`, {
    method: "PUT",
    body: JSON.stringify({ steps }),
  });
}

export function cancelInstance(id: string): Promise<InstanceDetail> {
  return request<InstanceDetail>(`/api/instances/${id}/cancel`, { method: "POST" });
}

/**
 * Uploads the one document an intake step is waiting for. The server reads it
 * and only then resumes the run, so a successful response means the file was
 * readable. The browser must not set content-type: multipart needs a boundary.
 */
export async function uploadIntake(
  instanceId: string,
  file: File,
): Promise<InstanceDetail> {
  const body = new FormData();
  body.append("file", file);

  let response = await fetch(`${BASE}/api/instances/${instanceId}/intake`, {
    method: "POST",
    body,
    credentials: "include",
  });
  if (response.status === 401 && (await refreshSession())) {
    response = await fetch(`${BASE}/api/instances/${instanceId}/intake`, {
      method: "POST",
      body,
      credentials: "include",
    });
  }
  const payload = await readResponseBody<ApiErrorEnvelope & InstanceDetail>(response);

  if (!response.ok) {
    const error = payload?.error;
    throw new ApiError(
      response.status,
      error?.code ?? "UNKNOWN",
      error?.message ?? `The file could not be read (${response.status}).`,
      error?.details ?? {},
    );
  }
  return payload as InstanceDetail;
}

/**
 * Stores one document that a terminal Gmail/Telegram node will send. The file
 * is written server-side and the node config only keeps its id and metadata.
 */
/* ---------------- documents library ---------------- */

export function listDocuments(): Promise<DocumentsResponse> {
  return request<DocumentsResponse>("/api/documents");
}

/** Uploads a DOCX/XLSX/PDF/JSON template and returns its detected schema. */
export async function uploadDocumentTemplate(input: {
  file: File;
  scope: DocumentScope;
  name?: string;
  description?: string;
}): Promise<DocumentTemplate> {
  const body = new FormData();
  body.append("file", input.file);
  body.append("scope", input.scope);
  if (input.name?.trim()) body.append("name", input.name.trim());
  if (input.description?.trim()) body.append("description", input.description.trim());

  const send = () =>
    fetch(`${BASE}/api/documents/templates`, {
      method: "POST",
      body,
      credentials: "include",
    });

  let response = await send();
  if (response.status === 401 && (await refreshSession())) {
    response = await send();
  }
  const payload = await readResponseBody<
    ApiErrorEnvelope & { template: DocumentTemplate }
  >(response);
  if (!response.ok) {
    const error = payload?.error;
    throw new ApiError(
      response.status,
      error?.code ?? "UNKNOWN",
      error?.message ?? `The template could not be uploaded (${response.status}).`,
      error?.details ?? {},
    );
  }
  return (payload as { template: DocumentTemplate }).template;
}

export async function deleteDocumentTemplate(templateId: string): Promise<void> {
  await request<{ deleted: true }>(
    `/api/documents/templates/${encodeURIComponent(templateId)}`,
    { method: "DELETE" },
  );
}

/** Fetches a private file and saves it under the name the server chose. */
export async function downloadDocument(
  kind: "templates" | "generated",
  documentId: string,
  fallbackName: string,
): Promise<void> {
  const send = () =>
    fetch(`${BASE}/api/documents/${kind}/${encodeURIComponent(documentId)}/download`, {
      credentials: "include",
    });
  let response = await send();
  if (response.status === 401 && (await refreshSession())) {
    response = await send();
  }
  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    const error = payload?.error;
    throw new ApiError(
      response.status,
      error?.code ?? "UNKNOWN",
      error?.message ?? `Could not download the document (${response.status}).`,
      error?.details ?? {},
    );
  }
  const disposition = response.headers.get("content-disposition") ?? "";
  const utf8 = /filename\*=UTF-8''([^;]+)/i.exec(disposition)?.[1];
  const quoted = /filename="?([^";]+)"?/i.exec(disposition)?.[1];
  const filename = utf8 ? decodeURIComponent(utf8) : quoted || fallbackName;
  const url = URL.createObjectURL(await response.blob());
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.rel = "noopener";
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1500);
}

/** Plain text of one generated document, for the library preview. */
export async function previewGeneratedDocument(
  documentId: string,
): Promise<GeneratedDocumentPreview> {
  const payload = await request<{ preview: GeneratedDocumentPreview }>(
    `/api/documents/generated/${encodeURIComponent(documentId)}/preview`,
  );
  return payload.preview;
}

/** Plain text of one uploaded template, with its placeholders visible. */
export async function previewDocumentTemplate(
  templateId: string,
): Promise<DocumentTemplatePreview> {
  const payload = await request<{ preview: DocumentTemplatePreview }>(
    `/api/documents/templates/${encodeURIComponent(templateId)}/preview`,
  );
  return payload.preview;
}

/** Removes one generated document, its row and its stored file. */
export async function deleteGeneratedDocument(documentId: string): Promise<void> {
  await request<{ deleted: boolean }>(
    `/api/documents/generated/${encodeURIComponent(documentId)}`,
    { method: "DELETE" },
  );
}

/** Test-fills a template with sample values without creating a workflow run. */
export async function testGenerateDocument(
  templateId: string,
  values: Record<string, unknown>,
  name?: string,
): Promise<GeneratedDocument> {
  const payload = await request<{ document: GeneratedDocument }>(
    "/api/documents/test-generate",
    {
      method: "POST",
      body: JSON.stringify({ templateId, values, name }),
    },
  );
  return payload.document;
}

export async function uploadWorkflowAttachment(
  file: File,
): Promise<WorkflowAttachment> {
  const body = new FormData();
  body.append("file", file);

  const send = () =>
    fetch(`${BASE}/api/attachments`, {
      method: "POST",
      body,
      credentials: "include",
    });

  let response = await send();
  if (response.status === 401 && (await refreshSession())) {
    response = await send();
  }
  const payload = await readResponseBody<
    ApiErrorEnvelope & { attachment: WorkflowAttachment }
  >(response);

  if (!response.ok) {
    const error = payload?.error;
    throw new ApiError(
      response.status,
      error?.code ?? "UNKNOWN",
      error?.message ?? `The document could not be uploaded (${response.status}).`,
      error?.details ?? {},
    );
  }
  return (payload as { attachment: WorkflowAttachment }).attachment;
}

/**
 * Opens the file a `document` step produced. Fetched with the session cookies
 * (so an expired access cookie can be refreshed), then shown via a blob URL.
 */
export async function openInstanceDocument(
  instanceId: string,
  stepId: string,
): Promise<void> {
  let response = await fetch(
    `${BASE}/api/instances/${instanceId}/documents/${stepId}`,
    {
      credentials: "include",
    },
  );
  if (response.status === 401 && (await refreshSession())) {
    response = await fetch(
      `${BASE}/api/instances/${instanceId}/documents/${stepId}`,
      {
          credentials: "include",
      },
    );
  }

  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    const error = payload?.error;
    throw new ApiError(
      response.status,
      error?.code ?? "UNKNOWN",
      error?.message ?? `Could not open the document (${response.status}).`,
      error?.details ?? {},
    );
  }

  const url = URL.createObjectURL(await response.blob());
  const opened = window.open(url, "_blank", "noopener");
  if (!opened) {
    URL.revokeObjectURL(url);
    throw new ApiError(
      0,
      "POPUP_BLOCKED",
      "The browser blocked the document tab — allow popups for this site and try again.",
      {},
    );
  }
  setTimeout(() => URL.revokeObjectURL(url), 60_000);
}

/** The server names the file; a blob URL ignores the URL path. */
function downloadName(header: string | null, fallback: string): string {
  if (!header) return fallback;
  const encoded = /filename\*=UTF-8''([^;]+)/i.exec(header);
  if (encoded) {
    try {
      return decodeURIComponent(encoded[1]);
    } catch {
      // Fall through to the plain form.
    }
  }
  const plain = /filename="?([^";]+)"?/i.exec(header);
  return plain ? plain[1] : fallback;
}

/**
 * Saves the file a `document` step produced, using the name the server sent.
 * The same endpoint can also be opened in a tab; this one keeps it on disk.
 */
export async function downloadInstanceDocument(
  instanceId: string,
  stepId: string,
  fallbackName = "case-document",
): Promise<void> {
  const send = () =>
    fetch(`${BASE}/api/instances/${instanceId}/documents/${stepId}`, {
      credentials: "include",
    });
  let response = await send();
  if (response.status === 401 && (await refreshSession())) {
    response = await send();
  }
  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    const error = payload?.error;
    throw new ApiError(
      response.status,
      error?.code ?? "UNKNOWN",
      error?.message ?? `Could not download the document (${response.status}).`,
      error?.details ?? {},
    );
  }

  const blob = await response.blob();
  const name = downloadName(
    response.headers.get("content-disposition"),
    `${fallbackName}.${blob.type === "application/pdf" ? "pdf" : "bin"}`,
  );
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = name;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60_000);
}

/* ---------------- audit trail ---------------- */

/** The audit module returns snake_case rows inside its success envelope. */
interface RawAuditEvent {
  event_id: string;
  seq: number;
  event_timestamp: string;
  actor_id: string;
  actor_role: "ADMIN" | "OPERATOR" | "AUDITOR" | "SYSTEM" | "AI";
  action: string;
  target_type: string;
  target_id: string;
  outcome: "SUCCESS" | "FAILURE";
  details: Record<string, unknown>;
  previous_hash: string;
  current_hash: string;
  execution_id: string | null;
  source: string;
}

function mapAuditEvent(raw: RawAuditEvent): AuditEvent {
  return {
    id: raw.event_id,
    sequence: raw.seq,
    recordedAt: raw.event_timestamp,
    actorId: raw.actor_id,
    actorRole: raw.actor_role.toLowerCase() as AuditEvent["actorRole"],
    action: raw.action,
    targetType: raw.target_type,
    targetId: raw.target_id,
    outcome: raw.outcome,
    details: raw.details ?? {},
    prevHash: raw.previous_hash,
    hash: raw.current_hash,
    executionId: raw.execution_id ?? null,
    source: raw.source,
  };
}

/** GET /executions row (snake_case, as the audit module sends it). */
interface RawAuditExecution {
  execution_id: string;
  event_count: number;
  first_event_at: string;
  last_event_at: string;
  last_action: string;
  provenance_id: string | null;
  summary: { objective: string; decision: string; approvals: string[]; result: string } | null;
  integrity_status: AuditIntegrity;
  last_lineage_check_at: string | null;
}

function mapAuditExecution(raw: RawAuditExecution): AuditExecution {
  return {
    executionId: raw.execution_id,
    eventCount: raw.event_count,
    firstEventAt: raw.first_event_at,
    lastEventAt: raw.last_event_at,
    lastAction: raw.last_action,
    provenanceId: raw.provenance_id ?? null,
    summary: raw.summary ?? null,
    integrity: raw.integrity_status,
    lastLineageCheckAt: raw.last_lineage_check_at ?? null,
  };
}

/** Jobs (one per execution_id), newest first. The backend allows at most 100 per page. */
export async function listAuditExecutions(
  options: { limit?: number; offset?: number } = {},
): Promise<{ executions: AuditExecution[]; total: number }> {
  const params = new URLSearchParams();
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined) params.set("offset", String(options.offset));
  const query = params.toString();
  const payload = await request<{
    success: true;
    data: RawAuditExecution[];
    metadata: { total: number };
  }>(`/api/v1/audit/executions${query ? `?${query}` : ""}`);
  return { executions: payload.data.map(mapAuditExecution), total: payload.metadata.total };
}

/** One job: every event (oldest first) and the seal of its provenance record. */
export async function getAuditExecution(executionId: string): Promise<AuditExecutionDetail> {
  const payload = await request<{
    success: true;
    data: {
      execution: RawAuditExecution;
      events: RawAuditEvent[];
      provenance: {
        provenance_id: string;
        lineage_hash: string;
        record_hash: string;
        sealed_at: string;
        event_ids: string[];
      } | null;
    };
  }>(`/api/v1/audit/executions/${encodeURIComponent(executionId)}`);
  const { execution, events, provenance } = payload.data;
  return {
    execution: mapAuditExecution(execution),
    events: events.map(mapAuditEvent),
    seal: provenance
      ? {
          provenanceId: provenance.provenance_id,
          lineageHash: provenance.lineage_hash,
          recordHash: provenance.record_hash,
          sealedAt: provenance.sealed_at,
          eventCount: provenance.event_ids.length,
        }
      : null,
  };
}

/**
 * Re-check one sealed job (audit:verify). The backend logs the result as
 * LINEAGE_VERIFIED or LINEAGE_VERIFICATION_FAILED; a job that was never sealed
 * answers 409 NOT_SEALED.
 */
export async function verifyLineage(executionId: string): Promise<AuditLineageResult> {
  const payload = await request<{
    success: true;
    data: {
      status: "VALID" | "INVALID";
      events_checked: number;
      problems: { reason: string; seq: number | null; detail: string | null }[];
      verified_at: string;
    };
  }>(`/api/v1/audit/executions/${encodeURIComponent(executionId)}/verify-lineage`, {
    method: "POST",
  });
  const result = payload.data;
  return {
    valid: result.status === "VALID",
    eventsChecked: result.events_checked,
    problems: result.problems.map((problem) => ({
      reason: problem.reason,
      seq: problem.seq ?? null,
      detail: problem.detail ?? null,
    })),
    verifiedAt: result.verified_at,
  };
}

export async function listAuditEvents(
  options: {
    limit?: number;
    offset?: number;
    action?: string;
    outcome?: AuditOutcome;
    actor?: string;
  } = {},
): Promise<AuditPage> {
  const params = new URLSearchParams();
  Object.entries(options).forEach(([key, value]) => {
    if (value !== undefined && value !== "") params.set(key, String(value));
  });
  const query = params.toString();
  const payload = await request<{
    success: true;
    data: RawAuditEvent[];
    metadata: { total: number; limit: number; offset: number };
  }>(`/api/v1/audit/events${query ? `?${query}` : ""}`);
  return {
    events: payload.data.map(mapAuditEvent),
    total: payload.metadata.total,
    limit: payload.metadata.limit,
    offset: payload.metadata.offset,
  };
}

export async function getAuditEvent(id: string): Promise<AuditEvent> {
  const payload = await request<{ success: true; data: { event: RawAuditEvent } }>(
    `/api/v1/audit/events/${encodeURIComponent(id)}`,
  );
  return mapAuditEvent(payload.data.event);
}

export async function verifyAudit(): Promise<AuditVerification> {
  const payload = await request<{
    success: true;
    data: {
      status: "VERIFIED" | "BROKEN";
      events_checked: number;
      broken_at_seq: number | null;
      verified_at: string;
      head_hash: string;
    };
  }>("/api/v1/audit/verify", { method: "POST", body: JSON.stringify({}) });
  const result = payload.data;
  return {
    verified: result.status === "VERIFIED",
    checked: result.events_checked,
    brokenAt: result.broken_at_seq,
    checkedAt: result.verified_at,
    headHash: result.head_hash,
  };
}

/**
 * Server-side audit export (auditor only). The backend checks the role, logs
 * AUDIT_EXPORTED and stores the file hash BEFORE it returns the file, so every
 * export is on the record. `request()` cannot be used: the answer is a file,
 * not JSON.
 */
export async function exportAudit(
  format: "JSON" | "PDF" = "JSON",
  allowRefresh = true,
): Promise<{ blob: Blob; fileName: string }> {
  const response = await fetch(`${BASE}/api/v1/audit/export`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ format }),
    credentials: "include",
  });

  if (response.status === 401 && allowRefresh && (await refreshSession())) {
    return exportAudit(format, false);
  }

  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    const error = payload?.error;
    throw new ApiError(
      response.status,
      error?.code ?? "UNKNOWN",
      error?.message ?? `Export failed (${response.status}).`,
      error?.details ?? {},
    );
  }

  const disposition = response.headers.get("content-disposition") ?? "";
  const fileName =
    /filename="([^"]+)"/.exec(disposition)?.[1] ??
    `case-audit-export.${format.toLowerCase()}`;
  return { blob: await response.blob(), fileName };
}
