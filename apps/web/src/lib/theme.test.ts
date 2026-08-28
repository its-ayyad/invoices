/**
 * Theme resolution, kept pure so it needs no DOM (decision D5).
 *
 * The property worth protecting is that "System" stays reactive: it must never
 * be persisted as a resolved value, or the page freezes against a later OS
 * change — which is the one thing "System" promises not to do.
 */
import { describe, expect, it } from "vitest";

import {
  THEME_PREFERENCES,
  applyTheme,
  isThemePreference,
  labelForTheme,
  readStoredTheme,
  resolveTheme,
  themeAttribute,
  writeStoredTheme,
} from "./theme";

describe("resolveTheme", () => {
  it("honours an explicit choice regardless of the OS", () => {
    expect(resolveTheme("light", true)).toBe("light");
    expect(resolveTheme("dark", false)).toBe("dark");
  });

  it("follows the OS when set to system", () => {
    expect(resolveTheme("system", true)).toBe("dark");
    expect(resolveTheme("system", false)).toBe("light");
  });
});

describe("themeAttribute", () => {
  it("stamps nothing for system, so the media query stays in charge", () => {
    expect(themeAttribute("system")).toBeNull();
    expect(themeAttribute("dark")).toBe("dark");
    expect(themeAttribute("light")).toBe("light");
  });
});

describe("applyTheme", () => {
  it("removes the attribute for system rather than writing a resolved value", () => {
    const calls: string[] = [];
    const root = {
      setAttribute: (k: string, v: string) => calls.push(`set ${k}=${v}`),
      removeAttribute: (k: string) => calls.push(`remove ${k}`),
    };

    applyTheme(root, "dark");
    applyTheme(root, "system");

    expect(calls).toEqual(["set data-theme=dark", "remove data-theme"]);
  });
});

describe("stored preference", () => {
  it("defaults to system when nothing is stored", () => {
    expect(readStoredTheme({ getItem: () => null })).toBe("system");
  });

  it("ignores a stored value that is not a preference", () => {
    expect(readStoredTheme({ getItem: () => "chartreuse" })).toBe("system");
  });

  it("survives a storage that throws", () => {
    // Private windows and blocked site data throw on access. A theme is a
    // convenience; failing to read one must never break the page.
    const hostile = {
      getItem: () => {
        throw new Error("blocked");
      },
    };
    expect(readStoredTheme(hostile)).toBe("system");

    expect(() =>
      writeStoredTheme(
        {
          setItem: () => {
            throw new Error("blocked");
          },
        },
        "dark",
      ),
    ).not.toThrow();
  });

  it("tolerates storage being absent entirely", () => {
    expect(readStoredTheme(undefined)).toBe("system");
    expect(() => writeStoredTheme(undefined, "light")).not.toThrow();
  });

  it("round-trips a real choice", () => {
    const store = new Map<string, string>();
    const storage = {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => void store.set(k, v),
    };
    writeStoredTheme(storage, "dark");
    expect(readStoredTheme(storage)).toBe("dark");
  });
});

describe("preferences", () => {
  it("offers exactly light, dark, and system", () => {
    expect([...THEME_PREFERENCES]).toEqual(["light", "dark", "system"]);
    for (const p of THEME_PREFERENCES) {
      expect(isThemePreference(p)).toBe(true);
      expect(labelForTheme(p)).toBeTruthy();
    }
  });

  it("rejects anything else", () => {
    expect(isThemePreference("Dark")).toBe(false);
    expect(isThemePreference(null)).toBe(false);
  });
});
