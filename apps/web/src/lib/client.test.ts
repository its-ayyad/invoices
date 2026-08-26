/**
 * Transport tests for `@chase/api-client`.
 *
 * The client is the one hand-written file in a generated package, so it is the
 * one file that can carry a bug the generator would not have made.
 */
import { ApiError, ChaseClient } from "@chase/api-client";
import { describe, expect, it, vi } from "vitest";

function clientWith(
  handler: (url: string, init: RequestInit) => Response,
  token: string | null = "test-token",
) {
  const fetchSpy = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) =>
    handler(String(input), init ?? {}),
  );
  const client = new ChaseClient({
    baseUrl: "http://api.test",
    getToken: async () => token,
    fetch: fetchSpy as unknown as typeof globalThis.fetch,
  });
  return { client, fetchSpy };
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

describe("ChaseClient", () => {
  it("attaches the bearer token", async () => {
    const { client, fetchSpy } = clientWith(() => json({ ok: true }));
    await client.get("/api/v1/me");

    const headers = new Headers(fetchSpy.mock.calls[0]![1]!.headers);
    expect(headers.get("Authorization")).toBe("Bearer test-token");
  });

  it("omits the header entirely when signed out", async () => {
    const { client, fetchSpy } = clientWith(() => json({ ok: true }), null);
    await client.get("/api/v1/me");

    const headers = new Headers(fetchSpy.mock.calls[0]![1]!.headers);
    expect(headers.has("Authorization")).toBe(false);
  });

  it("re-reads the token on every request", async () => {
    // Clerk refreshes short-lived tokens on demand. A client that captured the
    // string once would start sending an expired token about a minute in.
    const tokens = ["first", "second"];
    const getToken = vi.fn(async () => tokens.shift() ?? null);
    // The parameters are declared even though the body ignores them: without
    // them `mock.calls[n]` is typed as the empty tuple and indexing it is a
    // compile error rather than a runtime one.
    const fetchSpy = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) =>
      json({ ok: true }),
    );
    const client = new ChaseClient({
      baseUrl: "http://api.test",
      getToken,
      fetch: fetchSpy as unknown as typeof globalThis.fetch,
    });

    await client.get("/a");
    await client.get("/b");

    expect(getToken).toHaveBeenCalledTimes(2);
    expect(new Headers(fetchSpy.mock.calls[1]![1]!.headers).get("Authorization")).toBe(
      "Bearer second",
    );
  });

  it("serialises query parameters and drops null and undefined", async () => {
    const { client, fetchSpy } = clientWith(() => json({ data: [] }));
    await client.get("/api/v1/audit-logs", {
      query: { limit: 50, cursor: undefined, entity_type: null, unread: true },
    });

    const url = new URL(String(fetchSpy.mock.calls[0]![0]));
    expect(url.searchParams.get("limit")).toBe("50");
    expect(url.searchParams.get("unread")).toBe("true");
    expect(url.searchParams.has("cursor")).toBe(false);
    expect(url.searchParams.has("entity_type")).toBe(false);
  });

  it("sends the idempotency key when given one", async () => {
    const { client, fetchSpy } = clientWith(() => json({}, 201));
    await client.post("/api/v1/organizations", {
      body: { name: "Acme" },
      idempotencyKey: "key-1",
    });

    const headers = new Headers(fetchSpy.mock.calls[0]![1]!.headers);
    expect(headers.get("Idempotency-Key")).toBe("key-1");
    expect(headers.get("Content-Type")).toBe("application/json");
  });

  it("turns the error envelope into a typed ApiError", async () => {
    const { client } = clientWith(() =>
      json(
        {
          error: {
            code: "ONBOARDING_REQUIRED",
            message: "Create or join an organization to continue.",
            request_id: "req-123",
          },
        },
        409,
      ),
    );

    await expect(client.get("/api/v1/organizations/current")).rejects.toThrowError(ApiError);

    try {
      await client.get("/api/v1/organizations/current");
    } catch (error) {
      const apiError = error as ApiError;
      expect(apiError.status).toBe(409);
      expect(apiError.code).toBe("ONBOARDING_REQUIRED");
      expect(apiError.requestId).toBe("req-123");
      expect(apiError.isOnboardingRequired).toBe(true);
    }
  });

  it("carries field-level validation detail", async () => {
    const { client } = clientWith(() =>
      json(
        {
          error: {
            code: "VALIDATION_ERROR",
            message: "Some fields are invalid.",
            request_id: "req-9",
            details: [{ field: "timezone", issue: "unknown timezone" }],
          },
        },
        422,
      ),
    );

    try {
      await client.post("/api/v1/organizations", { body: {} });
      expect.unreachable("should have thrown");
    } catch (error) {
      expect((error as ApiError).details).toEqual([
        { field: "timezone", issue: "unknown timezone" },
      ]);
    }
  });

  it("synthesises an envelope when a proxy returns non-JSON", async () => {
    // A 502 from a load balancer carries HTML, not our envelope. Without this,
    // `undefined.code` explodes in a component and hides the real status.
    const { client } = clientWith(() => new Response("<html>502</html>", { status: 502 }));

    try {
      await client.get("/api/v1/me");
      expect.unreachable("should have thrown");
    } catch (error) {
      const apiError = error as ApiError;
      expect(apiError.status).toBe(502);
      expect(apiError.code).toBe("INTERNAL_ERROR");
    }
  });

  it("returns undefined for 204 rather than trying to parse a body", async () => {
    const { client } = clientWith(() => new Response(null, { status: 204 }));
    await expect(client.delete("/api/v1/memberships/abc")).resolves.toBeUndefined();
  });
});
