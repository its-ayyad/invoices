import * as React from "react";

import { cn } from "@/lib/utils";
import type { Tone } from "@/lib/receivables";

/**
 * State as shape and colour, not only as a word.
 *
 * Semantic tone is deliberately separate from the app's accent: "this is late"
 * has to read at a glance on a dense screen, and an accent-coloured badge would
 * say "this is ours" instead.
 */
const TONES: Record<Tone, string> = {
  critical: "border-destructive/40 bg-destructive/10 text-destructive",
  warning: "border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-400",
  positive: "border-emerald-600/40 bg-emerald-600/10 text-emerald-700 dark:text-emerald-400",
  neutral: "border-border bg-muted text-muted-foreground",
};

export function Badge({
  tone = "neutral",
  className,
  ...props
}: React.HTMLAttributes<HTMLSpanElement> & { tone?: Tone }) {
  return (
    <span
      className={cn(
        "inline-flex items-center whitespace-nowrap rounded-full border px-2 py-0.5",
        "text-xs font-medium",
        TONES[tone],
        className,
      )}
      {...props}
    />
  );
}
