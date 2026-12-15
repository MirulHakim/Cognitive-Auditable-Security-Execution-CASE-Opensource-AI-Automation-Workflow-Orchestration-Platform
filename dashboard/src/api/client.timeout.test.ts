import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, generateTemplate } from "./client";

/**
 * C-SAM-P2 follow-up C — the request timeout must cover the whole call.
 *
 * These tests use fake timers and controlled promises, so they never wait for a
 * real delay. `generateTemplate` is the caller with the 300-second budget.
 */

const TIMEOUT_MS = 300_000;
const fetchMock = vi.fn();

function jsonResponse(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: () => Promise.resolve(JSON.stringify(payload)),
  } as unknown as Response;
}

function neverResolves(_url: string, init: RequestInit = {}): Promise<Response> {
  return new Promise((_resolve, reject) => {
    init.signal?.addEventListener("abort", () =>
      reject(new DOMException("Aborted", "AbortError")),
    );
  });
}

describe("API request timeout", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    fetchMock.mockReset();
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("times out while waiting for response headers", async () => {
    fetchMock.mockImplementation(neverResolves);

    const call = generateTemplate("Review a refund request.");
    const assertion = expect(call).rejects.toMatchObject({
      code: "REQUEST_TIMEOUT",
      status: 504,
    });

    await vi.advanceTimersByTimeAsync(TIMEOUT_MS);
    await assertion;
  });

  it("times out while the response body is still being read", async () => {
    let bodyStarted = false;
    fetchMock.mockImplementation((_url: string, init: RequestInit = {}) =>
      Promise.resolve({
        ok: true,
        status: 200,
        text: () => {
          bodyStarted = true;
          return new Promise<string>((_resolve, reject) => {
            init.signal?.addEventListener("abort", () =>
              reject(new DOMException("Aborted", "AbortError")),
            );
          });
        },
      } as unknown as Response),
    );

    const call = generateTemplate("Review a refund request.");
    const assertion = expect(call).rejects.toMatchObject({
      code: "REQUEST_TIMEOUT",
    });

    // Headers arrived and the body read started, so only the body is pending.
    await vi.advanceTimersByTimeAsync(0);
    expect(bodyStarted).toBe(true);
    await vi.advanceTimersByTimeAsync(TIMEOUT_MS);
    await assertion;

    const signal = (fetchMock.mock.calls[0][1] as RequestInit).signal;
    expect(signal?.aborted).toBe(true);
  });

  it("returns a normal answer inside the timeout and clears its timer", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ template: { templateId: "t-1", name: "Refund" } }),
    );

    const result = await generateTemplate("Review a refund request.");

    expect(result.kind).toBe("template");
    expect(vi.getTimerCount()).toBe(0);
  });

  it("reports a network failure as a network failure, not a timeout", async () => {
    fetchMock.mockRejectedValue(new TypeError("Failed to fetch"));

    await expect(generateTemplate("Review a refund request.")).rejects.toThrow(
      "Failed to fetch",
    );
  });

  it("keeps the server's code and message for an HTTP error", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse(
        { error: { code: "UPSTREAM_UNAVAILABLE", message: "The AI service is not reachable." } },
        502,
      ),
    );

    const error = await generateTemplate("Review a refund request.").catch(
      (caught: unknown) => caught,
    );

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({
      status: 502,
      code: "UPSTREAM_UNAVAILABLE",
      message: "The AI service is not reachable.",
    });
  });
});
