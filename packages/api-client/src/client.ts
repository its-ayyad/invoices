/**
 * Hand-written, schema-typed transport for the Chase API.
 *
 * Everything type-shaped comes from `./schema` (generated). This file owns only
 * the three things a generator should not: bearer-token attachment, the single
 * error envelope, and cursor pagination.
 */
import type { paths } from "./schema";

/** The one error shape the API ever returns (API §2). */
export interface ApiErrorEnvelope {
  error: {
    code: string;
    message: string;
    details?: { field: string; issue: string }[];
    request_id: string;
  };
}

/**
 * Thrown for every non-2xx response.
 *
 * `code` is the stable machine-readable enum clients switch on; `message` is
 * already safe to display (no stack traces, SQL, tokens, or prompt text —
 * the server guarantees this, so callers never have to sanitize it).
 * `requestId` is echoed so a user can quote it in support.
 */
export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: { field: string; issue: string }[];
  readonly requestId: string;

  constructor(status: number, envelope: ApiErrorEnvelope) {
    super(envelope.error.message);
    this.name = "ApiError";
    this.status = status;
    this.code = envelope.error.code;
    this.details = envelope.error.details ?? [];
    this.requestId = envelope.error.request_id;
  }

  /** The caller has no organization yet; route them to /onboarding (API §1.3). */
  get isOnboardingRequired(): boolean {
    return this.code === "ONBOARDING_REQUIRED";
  }
}

export interface ClientOptions {
  baseUrl: string;
  /**
   * Returns the current Clerk session JWT, or null when signed out. Async
   * because Clerk refreshes short-lived tokens on demand — caching the string
   * in a closure would send an expired token after ~60s.
   */
  getToken: () => Promise<string | null>;
  fetch?: typeof globalThis.fetch;
}

export type Method = "GET" | "POST" | "PATCH" | "DELETE";

export interface RequestOptions {
  query?: Record<string, string | number | boolean | undefined | null>;
  body?: unknown;
  /** Required by the API on state-changing POSTs with external side effects. */
  idempotencyKey?: string;
  signal?: AbortSignal;
}

/** `{ data, next_cursor }` — the only list shape the API returns (API §2). */
export interface Page<T> {
  data: T[];
  next_cursor: string | null;
}

export class ChaseClient {
  readonly #baseUrl: string;
  readonly #getToken: () => Promise<string | null>;
  readonly #fetch: typeof globalThis.fetch;

  constructor(options: ClientOptions) {
    this.#baseUrl = options.baseUrl.replace(/\/+$/, "");
    this.#getToken = options.getToken;
    this.#fetch = options.fetch ?? globalThis.fetch.bind(globalThis);
  }

  async request<T>(method: Method, path: string, options: RequestOptions = {}): Promise<T> {
    const url = new URL(`${this.#baseUrl}${path}`);
    for (const [key, value] of Object.entries(options.query ?? {})) {
      if (value !== undefined && value !== null) url.searchParams.set(key, String(value));
    }

    const headers = new Headers({ Accept: "application/json" });
    const token = await this.#getToken();
    if (token !== null) headers.set("Authorization", `Bearer ${token}`);
    if (options.body !== undefined) headers.set("Content-Type", "application/json");
    if (options.idempotencyKey !== undefined) {
      headers.set("Idempotency-Key", options.idempotencyKey);
    }

    const response = await this.#fetch(url.toString(), {
      method,
      headers,
      ...(options.body === undefined ? {} : { body: JSON.stringify(options.body) }),
      ...(options.signal === undefined ? {} : { signal: options.signal }),
    });

    if (response.status === 204) return undefined as T;

    const payload: unknown = await response.json().catch(() => null);

    if (!response.ok) {
      throw new ApiError(response.status, normalizeError(response.status, payload));
    }
    return payload as T;
  }

  get<T>(path: string, options?: RequestOptions): Promise<T> {
    return this.request<T>("GET", path, options);
  }
  post<T>(path: string, options?: RequestOptions): Promise<T> {
    return this.request<T>("POST", path, options);
  }
  patch<T>(path: string, options?: RequestOptions): Promise<T> {
    return this.request<T>("PATCH", path, options);
  }
  delete<T>(path: string, options?: RequestOptions): Promise<T> {
    return this.request<T>("DELETE", path, options);
  }
}

/**
 * A 502 from a proxy, or a crash before our exception handlers run, will not
 * carry the envelope. Synthesize one rather than letting `undefined.code`
 * explode in a component and hide the real status.
 */
function normalizeError(status: number, payload: unknown): ApiErrorEnvelope {
  if (
    typeof payload === "object" &&
    payload !== null &&
    "error" in payload &&
    typeof (payload as ApiErrorEnvelope).error?.code === "string"
  ) {
    return payload as ApiErrorEnvelope;
  }
  return {
    error: {
      code: "INTERNAL_ERROR",
      message: `Request failed with status ${status}.`,
      request_id: "",
    },
  };
}

export type { paths };
