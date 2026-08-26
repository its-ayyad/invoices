import next from "@next/eslint-plugin-next";
import js from "@eslint/js";
import globals from "globals";
import tseslint from "typescript-eslint";

/**
 * Next's own rules, WITHOUT the `eslint-config-next` aggregate.
 *
 * Finding, verified 2026-08-24: `eslint-config-next@16.3.2` pulls
 * `eslint-plugin-react@7.37.5`, `eslint-plugin-import`, and
 * `eslint-plugin-jsx-a11y`, all of which declare `eslint <= ^9` and all of
 * which are unmaintained against ESLint 10. eslint-plugin-react does not merely
 * warn -- it CRASHES the run:
 *
 *     TypeError: Error while loading rule 'react/display-name':
 *     contextOrFilename.getFilename is not a function
 *
 * `context.getFilename()` was removed in ESLint 10. The plan pins
 * `eslint@10.9.0` and `typescript-eslint@8.67.0`, and typescript-eslint 8.67
 * does declare `eslint: ^10.0.0` -- so the pin is right and the aggregate is
 * what has to go.
 *
 * `@next/eslint-plugin-next` on its own has no such peer floor and carries the
 * rules that actually matter here (no-img-element, no-html-link-for-pages,
 * no-sync-scripts). React-specific linting is covered by the compiler and by
 * `tsc --noEmit`; revisit the aggregate when its plugins ship ESLint 10 support.
 */
export default tseslint.config(
  { ignores: [".next/**", "node_modules/**", "next-env.d.ts"] },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  {
    files: ["src/**/*.{ts,tsx}"],
    plugins: { "@next/next": next },
    languageOptions: {
      globals: { ...globals.browser, ...globals.node },
      parserOptions: { ecmaFeatures: { jsx: true } },
    },
    rules: {
      ...next.configs.recommended.rules,
      ...next.configs["core-web-vitals"].rules,
      "@typescript-eslint/consistent-type-imports": "error",
      "@typescript-eslint/no-unused-vars": [
        "error",
        { argsIgnorePattern: "^_", varsIgnorePattern: "^_" },
      ],
    },
  },
);
