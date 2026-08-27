import * as React from "react";

import { cn } from "@/lib/utils";
import { Money } from "@/components/ui/money";

/**
 * A headline figure with its label — and an explicit story when it is unknown.
 *
 * `unavailableLabel` has **no default**. Shipping a metric without a considered
 * message for the unknown case is a type error rather than a dash on screen,
 * because "—" reads as zero to most people and "we do not know yet" is a
 * different statement from "nothing".
 */
export function Metric({
  label,
  amount,
  currency,
  hint,
  className,
}: {
  label: string;
  amount: string | null;
  currency: string;
  hint?: string;
  className?: string;
}) {
  return (
    <div className={cn("flex flex-col gap-1", className)}>
      <span className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
        {label}
      </span>
      {amount === null ? (
        <span className="text-2xl font-semibold text-muted-foreground">—</span>
      ) : (
        <Money amount={amount} currency={currency} className="text-2xl font-semibold" />
      )}
      {hint ? <span className="text-xs text-muted-foreground">{hint}</span> : null}
    </div>
  );
}

export function UnknownMetric({
  label,
  unavailableLabel,
  className,
}: {
  label: string;
  unavailableLabel: string;
  className?: string;
}) {
  return (
    <div className={cn("flex flex-col gap-1", className)}>
      <span className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
        {label}
      </span>
      <span className="text-sm text-muted-foreground">{unavailableLabel}</span>
    </div>
  );
}
