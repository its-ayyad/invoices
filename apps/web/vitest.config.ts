import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    // Node, not jsdom: these tests cover the transport -- token attachment,
    // the error envelope, query serialisation -- which has no DOM in it.
    // Component tests arrive with the components worth testing, in Phase 3.
    environment: "node",
    include: ["src/**/*.test.ts"],
  },
});
