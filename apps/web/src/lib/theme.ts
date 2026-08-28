/**
 * Light / Dark / System, with the decision logic kept pure.
 *
 * Three states, not two. "System" is the default and stamps **no attribute**,
 * so the stylesheet's `prefers-color-scheme` query decides. An explicit choice
 * stamps `data-theme` on `<html>`, which the stylesheet is written to honour in
 * both directions.
 *
 * `resolveTheme` is separated from the DOM and storage so it can be tested
 * without jsdom (decision D5 — Phase 3.5 adds no frontend test dependency).
 */

export type ThemePreference = "light" | "dark" | "system";
export type ResolvedTheme = "light" | "dark";

export const THEME_STORAGE_KEY = "chase.theme";
export const THEME_PREFERENCES: readonly ThemePreference[] = ["light", "dark", "system"];

export function isThemePreference(value: unknown): value is ThemePreference {
  return value === "light" || value === "dark" || value === "system";
}

/** What the page should actually render as. */
export function resolveTheme(
  preference: ThemePreference,
  systemPrefersDark: boolean,
): ResolvedTheme {
  if (preference === "system") return systemPrefersDark ? "dark" : "light";
  return preference;
}

/**
 * The value to stamp on `<html>`, or `null` to stamp nothing.
 *
 * "System" deliberately removes the attribute rather than writing a resolved
 * value: leaving `data-theme="light"` behind would freeze the page against a
 * later OS change, which is the one thing "System" promises not to do.
 */
export function themeAttribute(preference: ThemePreference): ResolvedTheme | null {
  return preference === "system" ? null : preference;
}

export function labelForTheme(preference: ThemePreference): string {
  switch (preference) {
    case "light":
      return "Light";
    case "dark":
      return "Dark";
    case "system":
      return "System";
  }
}

/** Read the stored preference, tolerating a blocked or empty store. */
export function readStoredTheme(storage: Pick<Storage, "getItem"> | undefined): ThemePreference {
  if (storage === undefined) return "system";
  try {
    const raw = storage.getItem(THEME_STORAGE_KEY);
    return isThemePreference(raw) ? raw : "system";
  } catch {
    // Private windows and blocked site data throw on access. A theme is a
    // convenience; failing to read one must never break the page.
    return "system";
  }
}

export function writeStoredTheme(
  storage: Pick<Storage, "setItem"> | undefined,
  preference: ThemePreference,
): void {
  if (storage === undefined) return;
  try {
    storage.setItem(THEME_STORAGE_KEY, preference);
  } catch {
    /* see readStoredTheme */
  }
}

/** Apply a preference to a document element. */
export function applyTheme(root: { setAttribute: (k: string, v: string) => void; removeAttribute: (k: string) => void }, preference: ThemePreference): void {
  const attribute = themeAttribute(preference);
  if (attribute === null) root.removeAttribute("data-theme");
  else root.setAttribute("data-theme", attribute);
}
