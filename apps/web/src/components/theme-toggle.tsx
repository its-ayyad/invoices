"use client";

import * as React from "react";

import { Select } from "@/components/ui/select";
import {
  THEME_PREFERENCES,
  applyTheme,
  labelForTheme,
  readStoredTheme,
  writeStoredTheme,
} from "@/lib/theme";
import type { ThemePreference } from "@/lib/theme";

/**
 * Light / Dark / System.
 *
 * Deliberately small: no context provider, no backend, no new dependency. The
 * preference lives in `localStorage` and is applied to `<html>`, which is all
 * the stylesheet needs.
 */
export function ThemeToggle() {
  const [preference, setPreference] = React.useState<ThemePreference>("system");

  // Read on mount rather than during render: the server has no localStorage,
  // and reading it during render would make the first paint disagree with the
  // markup React hydrated.
  React.useEffect(() => {
    setPreference(readStoredTheme(globalThis.localStorage));
  }, []);

  React.useEffect(() => {
    applyTheme(document.documentElement, preference);
  }, [preference]);

  return (
    <Select
      label="Theme"
      value={preference}
      onChange={(event) => {
        const next = event.target.value as ThemePreference;
        setPreference(next);
        writeStoredTheme(globalThis.localStorage, next);
      }}
    >
      {THEME_PREFERENCES.map((value) => (
        <option key={value} value={value}>
          {labelForTheme(value)}
        </option>
      ))}
    </Select>
  );
}
