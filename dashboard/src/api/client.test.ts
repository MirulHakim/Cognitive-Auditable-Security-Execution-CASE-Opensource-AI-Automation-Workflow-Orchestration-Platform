import { afterEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  createTemplate,
  downloadDocument,
  getIngressStatus,
  getMe,
  listTemplateVersions,
  listTemplates,
  uploadDocumentTemplate,
} from "./client";

type FakeResponse = {
  ok: boolean;
  status: number;
  text: () => Promise<string>;
  json: () => Promise<unknown>;
  blob: () => Promise<Blob>;
  headers: { get: (name: string) => string | null };
};

function reply(
  body: unknown,
  status = 200,
  headers: Record<string, string> = { "content-type": "application/json" },
): FakeResponse {
  const text = body === undefined ? "" : typeof body === "string" ? body : JSON.stringify(body);
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => text,
    json: async () => JSON.parse(text),
    blob: async () => new Blob([text]),
    headers: { get: (name) => headers[name.toLowerCase()] ?? null },
  };
}

function mockFetch(...responses: FakeResponse[]) {
  const fetchMock = vi.fn();
  for (const response of responses) fetchMock.mockResolvedValueOnce(response);
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("session requests", () => {
  it("sends the HttpOnly session cookie to /me and returns the member", async () => {
    const fetchMock = mockFetch(
      reply({ operator: { id: "u-1", displayName: "Ada" }, permissions: ["template:read"] }),
    );

    const me = await getMe();

    expect(me.operator.displayName).toBe("Ada");
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/operators/me",
      expect.objectContaining({ credentials: "include" }),
    );
  });

  it("refreshes once on 401 and replays the same request", async () => {
    const fetchMock = mockFetch(
      reply({ error: { code: "SESSION_EXPIRED" } }, 401),
      reply({ ok: true }, 200),
      reply({ operator: { id: "u-1" }, permissions: ["workflow:start"] }),
    );

    await getMe();

    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(fetchMock.mock.calls[1][0]).toBe("/api/auth/refresh");
    expect(fetchMock.mock.calls[1][1]).toMatchObject({ method: "POST", credentials: "include" });
    expect(fetchMock.mock.calls[2][0]).toBe("/api/operators/me");
  });

  it("does not refresh when the refresh endpoint itself fails", async () => {
    const fetchMock = mockFetch(
      reply({ error: { code: "SESSION_MISSING" } }, 401),
      reply(undefined, 401),
    );

    await expect(getMe()).rejects.toMatchObject({ status: 401, code: "SESSION_MISSING" });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

describe("API error handling", () => {
  it("keeps the server's structured code, message and details", async () => {
    mockFetch(
      reply(
        { error: { code: "VALIDATION_ERROR", message: "Bad body", details: { fields: ["name"] } } },
        422,
      ),
    );

    const caught = await getMe().catch((error: unknown) => error);

    expect(caught).toBeInstanceOf(ApiError);
    expect(caught).toMatchObject({
      status: 422,
      code: "VALIDATION_ERROR",
      message: "Bad body",
      details: { fields: ["name"] },
    });
  });

  it("turns an HTML proxy error into an ApiError instead of a SyntaxError", async () => {
    mockFetch(reply("<html>Bad gateway</html>", 502, { "content-type": "text/html" }));

    const caught = await getMe().catch((error: unknown) => error);

    expect(caught).toBeInstanceOf(ApiError);
    expect(caught).toMatchObject({
      status: 502,
      code: "UNKNOWN",
      message: "Request failed (502).",
    });
  });
});

describe("templates", () => {
  it("lists templates with the active/status filters", async () => {
    const fetchMock = mockFetch(reply({ templates: [{ templateId: "t-1" }] }));

    const templates = await listTemplates({ status: "PENDING", is_active: "true" });

    expect(templates).toEqual([{ templateId: "t-1" }]);
    expect(fetchMock.mock.calls[0][0]).toBe(
      "/api/templates?status=PENDING&is_active=true",
    );
  });

  it("creates a template with the name and steps body", async () => {
    const fetchMock = mockFetch(reply({ template: { templateId: "t-2", name: "Refund" } }, 201));

    const template = await createTemplate({
      name: "Refund",
      steps: [{ id: "notice-1", type: "notification" }],
    });

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/templates");
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({
      name: "Refund",
      steps: [{ id: "notice-1", type: "notification" }],
    });
    expect(template.templateId).toBe("t-2");
  });

  it("asks for the version lineage by id", async () => {
    const fetchMock = mockFetch(
      reply({ versions: [{ version: 2 }, { version: 1 }] }),
    );

    const versions = await listTemplateVersions("t/1");

    expect(fetchMock.mock.calls[0][0]).toBe("/api/templates/t%2F1/versions");
    expect(versions.map((row) => row.version)).toEqual([2, 1]);
  });
});

describe("documents", () => {
  it("uploads a template as multipart with its scope", async () => {
    const fetchMock = mockFetch(
      reply({ template: { id: "doc-1", name: "Invoice", placeholderCount: 1 } }, 201),
    );
    const file = new File(["PK"], "Invoice.docx", {
      type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    });

    const template = await uploadDocumentTemplate({
      file,
      scope: "PERSONAL",
      name: "Invoice",
    });

    const init = fetchMock.mock.calls[0][1] as RequestInit;
    const body = init.body as FormData;
    expect(fetchMock.mock.calls[0][0]).toBe("/api/documents/templates");
    expect(init.method).toBe("POST");
    expect(init.credentials).toBe("include");
    expect((body.get("file") as File).name).toBe("Invoice.docx");
    expect(body.get("scope")).toBe("PERSONAL");
    expect(body.get("name")).toBe("Invoice");
    expect(template.id).toBe("doc-1");
  });

  it("reports an upload rejection with the server's limit code", async () => {
    mockFetch(
      reply(
        { error: { code: "DOCUMENT_TOO_LARGE", message: "Templates must be 15 MB or smaller." } },
        413,
      ),
    );
    const file = new File(["x"], "large.pdf", { type: "application/pdf" });

    await expect(
      uploadDocumentTemplate({ file, scope: "PERSONAL" }),
    ).rejects.toMatchObject({ status: 413, code: "DOCUMENT_TOO_LARGE" });
  });

  it("downloads through a blob and honours the server filename", async () => {
    const createObjectURL = vi.fn(() => "blob:document");
    const revokeObjectURL = vi.fn();
    Object.assign(URL, { createObjectURL, revokeObjectURL });
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
    mockFetch(
      reply("file-bytes", 200, {
        "content-type": "application/pdf",
        "content-disposition": "attachment; filename*=UTF-8''CASE%20report.pdf",
      }),
    );
    vi.useFakeTimers();
    try {
      await downloadDocument("generated", "doc/1", "fallback.pdf");
      vi.advanceTimersByTime(1600);
    } finally {
      vi.useRealTimers();
    }

    expect(click).toHaveBeenCalled();
    expect(createObjectURL).toHaveBeenCalled();
    expect(revokeObjectURL).toHaveBeenCalled();
  });
});

describe("ingress listener status", () => {
  it("fetches the caller's listener health with the session cookie", async () => {
    const fetchMock = mockFetch(
      reply({
        enabled: true,
        listeners: [
          {
            channel: "TELEGRAM",
            label: "Telegram",
            state: "CONFLICT",
            healthy: false,
            stale: false,
            connected: true,
            pollIntervalSeconds: 15,
            lastPollAt: null,
            lastSuccessAt: "2026-12-07T10:00:00Z",
            lastErrorCode: "TELEGRAM_CONFLICT",
            lastErrorAt: "2026-12-07T10:00:03Z",
            queue: { claimed: 1, failed: 0, deadLetter: 2 },
          },
        ],
        reliability: {
          leaseSeconds: 120,
          claimStaleSeconds: 300,
          maxClaimAttempts: 5,
          gmailAuthRequired: true,
        },
        checkedAt: "2026-12-07T10:00:05Z",
      }),
    );

    const status = await getIngressStatus();

    expect(fetchMock).toHaveBeenCalledWith(
      "/api/ingress/status",
      expect.objectContaining({ credentials: "include" }),
    );
    expect(status.listeners[0].state).toBe("CONFLICT");
    expect(status.listeners[0].lastPollAt).toBeNull();
    expect(status.listeners[0].queue.deadLetter).toBe(2);
    expect(status.reliability.maxClaimAttempts).toBe(5);
  });

  it("surfaces a refused read as an ApiError instead of empty health", async () => {
    mockFetch(
      reply(
        { error: { code: "PERMISSION_DENIED", message: "You cannot read this." } },
        403,
      ),
    );

    await expect(getIngressStatus()).rejects.toMatchObject({
      status: 403,
      code: "PERMISSION_DENIED",
    });
  });
});
