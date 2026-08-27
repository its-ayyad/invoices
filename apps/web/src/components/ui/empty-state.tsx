import * as React from "react";

import { Card, CardDescription, CardTitle } from "@/components/ui/card";

/**
 * The states a receivables screen is in more often than anyone expects.
 *
 * On a freshly connected ledger most of this product is empty, and an empty
 * screen that looks broken is indistinguishable from one that is.
 */
export function EmptyState({
  title,
  description,
  action,
}: {
  title: string;
  description: string;
  action?: React.ReactNode;
}) {
  return (
    <Card className="flex flex-col items-start gap-3">
      <div>
        <CardTitle>{title}</CardTitle>
        <CardDescription className="mt-2 max-w-prose">{description}</CardDescription>
      </div>
      {action}
    </Card>
  );
}
