import js from "@eslint/js";
import tseslint from "typescript-eslint";

/**
 * `src/schema.ts` is a build artifact. Linting generated code produces findings
 * nobody can act on -- the fix would be hand-editing the file, which is exactly
 * what the generation contract forbids.
 */
export default tseslint.config(
  { ignores: ["src/schema.ts", "dist/**", "node_modules/**"] },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  {
    files: ["src/**/*.ts"],
    rules: {
      "@typescript-eslint/consistent-type-imports": "error",
    },
  },
);
