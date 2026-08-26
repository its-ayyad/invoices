import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import type { NextConfig } from "next";

/**
 * There is ONE `.env`, at the repository root.
 *
 * Next only looks for env files in its own project directory (`apps/web`), so
 * without this the root `.env` — the one `make bootstrap` creates, the one the
 * API and the workers read — would be invisible to the web app, and Clerk keys
 * would have to be maintained in two files that silently drift apart.
 *
 * Deliberately hand-rolled rather than pulling in `dotenv`: this only has to
 * parse our own file, whose format is fixed by `.env.example` (comments on
 * their own lines, no `${VAR}` interpolation — pydantic-settings does not
 * interpolate either, so the two readers agree).
 *
 * Real environment variables always win, which is what makes the containers and
 * CI work: they pass configuration as actual env vars and ship no `.env` at all.
 */
const repoRoot = resolve(dirname(fileURLToPath(import.meta.url)), "../..");

function loadRootEnv(): void {
  let contents: string;
  try {
    contents = readFileSync(resolve(repoRoot, ".env"), "utf8");
  } catch {
    return; // No .env — containers and CI supply real env vars.
  }

  for (const line of contents.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (trimmed === "" || trimmed.startsWith("#")) continue;

    const separator = trimmed.indexOf("=");
    if (separator === -1) continue;

    const key = trimmed.slice(0, separator).trim();
    let value = trimmed.slice(separator + 1).trim();

    // Strip one layer of matching quotes, e.g. EMAIL_FROM="Chase <noreply@…>".
    if (
      (value.startsWith('"') && value.endsWith('"') && value.length > 1) ||
      (value.startsWith("'") && value.endsWith("'") && value.length > 1)
    ) {
      value = value.slice(1, -1);
    }

    if (process.env[key] === undefined) process.env[key] = value;
  }
}

loadRootEnv();

/**
 * Clerk's publishable key is not a secret, but it is needed in two places: the
 * browser bundle (`NEXT_PUBLIC_…`) and the backend's settings model
 * (`CLERK_PUBLISHABLE_KEY`). Deriving one from the other keeps `.env` down to a
 * single entry — two entries for one value is a mismatch waiting to happen, and
 * a mismatched publishable key fails as a confusing runtime error in the
 * browser rather than as a clear one at boot.
 */
const publishableKey =
  process.env.NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY ?? process.env.CLERK_PUBLISHABLE_KEY ?? "";

const config: NextConfig = {
  reactStrictMode: true,
  // `@chase/api-client` ships TypeScript source rather than a build artifact --
  // it is a workspace package, not a published one, so there is no reason to
  // maintain a build step for it. Next must therefore compile it.
  transpilePackages: ["@chase/api-client"],
  typedRoutes: true,
  env: {
    NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY: publishableKey,
    NEXT_PUBLIC_API_URL: process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000",
    // Where OUR sign-in and sign-up pages live. Set here rather than in `.env`
    // because they are facts about this app's routing, not about a deployment —
    // nobody should have to configure them per environment.
    //
    // Without these, `auth.protect()` in proxy.ts redirects an unauthenticated
    // visitor to Clerk's hosted Account Portal instead of to `/login`, and the
    // sign-in they complete lands them back outside our shell.
    NEXT_PUBLIC_CLERK_SIGN_IN_URL: "/login",
    NEXT_PUBLIC_CLERK_SIGN_UP_URL: "/signup",
  },
  headers: async () => [
    {
      // SECURITY §5. The API is bearer-only and sets no cookies, so these
      // protect the web origin rather than the API surface.
      source: "/:path*",
      headers: [
        { key: "X-Content-Type-Options", value: "nosniff" },
        { key: "X-Frame-Options", value: "DENY" },
        { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
        {
          key: "Strict-Transport-Security",
          value: "max-age=63072000; includeSubDomains; preload",
        },
      ],
    },
  ],
};

export default config;
