# `@chase/api-client`

**Generated. Do not hand-edit `src/schema.ts` or `openapi.json`.**

`src/schema.ts` and `openapi.json` are build artifacts produced by `make gen-client`
from the FastAPI OpenAPI 3.1 schema, and committed so that a clean clone typechecks
without first booting the API. CI regenerates them and fails on a diff — which is
both the determinism check and the "hand-editing is a lint failure" rule
(ARCHITECTURE §4), enforced mechanically rather than socially.

`src/client.ts` is **not** generated. It is a small hand-written fetch wrapper that is
typed *by* the generated schema: it owns bearer-token attachment, the one error
envelope (API §2), and cursor pagination. Keeping it hand-written means the generator
stays a pure types emitter and never has to be configured to produce runtime code.

This package is the entire reason mobile is cheap in Phase 9: web and, later, Expo
consume exactly these types against exactly one backend.

## Why its `typescript` differs from the repo's

The workspace pins `typescript@6.0.3` (typescript-eslint 8.67.0 declares
`typescript: ">=4.8.4 <6.1.0"`, so TS 7 would break typed linting — plan finding 2).
`openapi-typescript@7.13.0` declares `typescript: ^5.x` as a peer. Rather than install
a package outside its declared peer range or downgrade the whole repo, this package
carries its own `typescript@5.9.3` **as a build tool only**. pnpm's isolated
`node_modules` keeps it here. The emitted `.d.ts`-style output is plain TypeScript and
is consumed by `apps/web` under TS 6.0.3.
