import * as React from "react";

import { cn } from "@/lib/utils";

export function Select({
  className,
  label,
  ...props
}: React.SelectHTMLAttributes<HTMLSelectElement> & { label: string }) {
  const id = React.useId();
  return (
    <span className="flex items-center gap-2">
      <label htmlFor={id} className="text-xs text-muted-foreground">
        {label}
      </label>
      <select
        id={id}
        className={cn(
          "h-8 rounded-[var(--radius)] border border-border bg-background px-2 text-sm",
          className,
        )}
        {...props}
      />
    </span>
  );
}
