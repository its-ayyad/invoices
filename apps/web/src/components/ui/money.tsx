import * as React from "react";

import { cn } from "@/lib/utils";
import { formatMoney } from "@/lib/receivables";

/**
 * Money, formatted from the decimal string the API sent.
 *
 * The `amount` prop is a **string** and stays one until `Intl.NumberFormat`
 * needs it. `Number("12450.0000")` is a lossy step nobody notices until an
 * invoice is large enough to lose a cent, and a receivables product cannot
 * afford that class of bug.
 */
export function Money({
  amount,
  currency,
  className,
  ...props
}: React.HTMLAttributes<HTMLSpanElement> & { amount: string; currency: string }) {
  return (
    <span className={cn("tabular-nums", className)} {...props}>
      {formatMoney(amount, currency)}
    </span>
  );
}
