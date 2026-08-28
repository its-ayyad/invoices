"use client";

/**
 * `/settings/integrations` — status, sync, disconnect.
 *
 * Deliberately small (P6): status · connected company · last sync · record
 * counts · sync now · error state · disconnect/reconnect. Invoice browsing is
 * Phase 3; building it here would be building against screens that do not exist.
 *
 * This is also the **Reconnect URL** registered with Intuit (QB6), so it has to
 * be the page that can actually fix a broken connection — which is why the
 * error state and the reconnect button live here rather than on a dashboard.
 */

import { useSearchParams } from "next/navigation";
import * as React from "react";

import { Button } from "@/components/ui/button";
import { Card, CardDescription, CardTitle } from "@/components/ui/card";
import {
  errorMessage,
  useConnectQuickBooks,
  useDisconnectAccounting,
  useIntegrations,
  useMe,
  useSyncHistory,
  useRefreshAfterSync,
  useSyncJob,
  useTriggerSync,
} from "@/lib/api";
import { syncProgressLabel } from "@/lib/receivables";
import { isSyncJobActive } from "@/lib/sync-job";

/** The `?status=` values the OAuth callback redirects back with. */
const CALLBACK_MESSAGES: Record<string, { tone: "ok" | "bad"; text: string }> = {
  connected: { tone: "ok", text: "QuickBooks connected. Your first import has started." },
  declined: { tone: "bad", text: "You declined the QuickBooks authorization." },
  expired: {
    tone: "bad",
    text: "That authorization link expired before it was used. Please try again.",
  },
  invalid: { tone: "bad", text: "QuickBooks sent an incomplete response. Please try again." },
  already_connected: {
    tone: "bad",
    text: "That QuickBooks company is already connected to another Chase organization.",
  },
  failed: { tone: "bad", text: "We could not complete the connection. Please try again." },
};

const STATUS_LABEL: Record<string, string> = {
  CONNECTED: "Connected",
  EXPIRED: "Reconnection required",
  REVOKED: "Access revoked",
  ERROR: "Sync error",
  DISCONNECTED: "Disconnected",
};

export default function IntegrationsPage() {
  return (
    <React.Suspense fallback={null}>
      <Integrations />
    </React.Suspense>
  );
}

function Integrations() {
  const params = useSearchParams();
  const { data: me } = useMe();
  const { data, isPending } = useIntegrations();
  const { data: history } = useSyncHistory();

  const connect = useConnectQuickBooks();
  const disconnect = useDisconnectAccounting();
  const triggerSync = useTriggerSync();

  const [jobId, setJobId] = React.useState<string | null>(null);
  const { data: polledJob } = useSyncJob(jobId);
  const refreshAfterSync = useRefreshAfterSync();

  const isAdmin = me?.role === "OWNER" || me?.role === "ADMIN";
  const callback = CALLBACK_MESSAGES[params.get("status") ?? ""];
  const accounting = data?.accounting ?? null;

  // The server's view wins. `active_sync_job` covers the automatic first import
  // after OAuth -- which this tab never got a job id for, because the browser
  // arrived via a redirect from Intuit.
  const activeJob = accounting?.active_sync_job ?? null;
  const job = polledJob ?? activeJob;
  const live = activeJob ?? (isSyncJobActive(polledJob?.status) ? polledJob : null);

  // Stop polling once the job reaches a terminal state, and refresh what the
  // import just changed. The job being polled is the one the worker actually
  // ran, so reaching a terminal status means the counts on this page are now
  // stale rather than merely unconfirmed.
  React.useEffect(() => {
    if (polledJob === undefined || isSyncJobActive(polledJob.status)) return;
    setJobId(null);
    refreshAfterSync();
  }, [polledJob, refreshAfterSync]);

  // The same refresh for an import this tab did not start: once the server
  // stops reporting an active job, whatever it imported is now visible.
  const hadActiveJob = React.useRef(false);
  React.useEffect(() => {
    if (activeJob !== null) {
      hadActiveJob.current = true;
      return;
    }
    if (hadActiveJob.current) {
      hadActiveJob.current = false;
      refreshAfterSync();
    }
  }, [activeJob, refreshAfterSync]);

  async function onSync(full: boolean) {
    const started = await triggerSync.mutateAsync(full);
    setJobId(started.id);
  }

  return (
    <div className="grid gap-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Integrations</h1>
        <p className="mt-2 text-sm text-muted-foreground">
          Chase reads your invoices from the accounting system you already use. You never enter
          them here.
        </p>
      </div>

      {callback !== undefined && (
        <p
          className={
            callback.tone === "ok"
              ? "rounded-[var(--radius)] border border-border bg-muted p-3 text-sm"
              : "rounded-[var(--radius)] border border-destructive p-3 text-sm text-destructive"
          }
        >
          {callback.text}
        </p>
      )}

      <Card>
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <CardTitle>QuickBooks Online</CardTitle>
            {isPending ? (
              <CardDescription className="mt-2">Loading…</CardDescription>
            ) : accounting === null ? (
              <CardDescription className="mt-2">
                Not connected. Connecting imports your customers, invoices, and payments.
              </CardDescription>
            ) : (
              <div className="mt-2 grid gap-1 text-sm text-muted-foreground">
                <p>
                  <span className="text-foreground">
                    {STATUS_LABEL[accounting.status] ?? accounting.status}
                  </span>
                  {accounting.company_name !== null && ` · ${accounting.company_name}`}
                </p>
                <p>
                  Last sync:{" "}
                  {accounting.last_synced_at === null
                    ? "never"
                    : new Date(accounting.last_synced_at).toLocaleString()}
                </p>
                <p>
                  {accounting.counts.customers} customers · {accounting.counts.invoices} invoices
                  · {accounting.counts.payments} payments
                </p>
              </div>
            )}
          </div>

          {isAdmin && (
            <div className="flex flex-wrap gap-2">
              {accounting === null ? (
                <Button onClick={() => connect.mutate()} disabled={connect.isPending}>
                  {connect.isPending ? "Redirecting…" : "Connect QuickBooks"}
                </Button>
              ) : (
                <>
                  <Button
                    variant="secondary"
                    onClick={() => void onSync(false)}
                    disabled={triggerSync.isPending || jobId !== null || live !== null}
                  >
                    {jobId !== null || live !== null ? "Syncing…" : "Sync now"}
                  </Button>
                  {accounting.status !== "CONNECTED" && (
                    <Button onClick={() => connect.mutate()} disabled={connect.isPending}>
                      Reconnect
                    </Button>
                  )}
                  <Button
                    variant="ghost"
                    onClick={() => disconnect.mutate()}
                    disabled={disconnect.isPending}
                  >
                    Disconnect
                  </Button>
                </>
              )}
            </div>
          )}
        </div>

        {/* The error state is plain language, never a provider stack trace: a
            business owner reads this, and it has to tell them what to do. */}
        {accounting?.last_error != null && (
          <p className="mt-4 text-sm text-destructive">{accounting.last_error}</p>
        )}

        {(connect.isError || disconnect.isError || triggerSync.isError) && (
          <p className="mt-4 text-sm text-destructive">
            {errorMessage(connect.error ?? disconnect.error ?? triggerSync.error)}
          </p>
        )}

        {job != null && (jobId !== null || live !== null) && (
          <p
            className={
              job.status === "FAILED"
                ? "mt-4 text-sm text-destructive"
                : "mt-4 text-sm text-muted-foreground"
            }
          >
            {syncProgressLabel(job.status, job.records_synced)}
            {job.error !== null && job.status !== "SUCCEEDED" && ` — ${job.error}`}
          </p>
        )}
      </Card>

      {history !== undefined && history.data.length > 0 && (
        <Card>
          <CardTitle>Recent syncs</CardTitle>
          <ul className="mt-4 divide-y divide-border">
            {history.data.map((entry) => (
              <li key={entry.id} className="flex items-center justify-between gap-4 py-3">
                <div>
                  <p className="text-sm font-medium">
                    {entry.status}
                    {entry.forced_full && (
                      <span className="ml-2 text-xs text-muted-foreground">full reconcile</span>
                    )}
                  </p>
                  <p className="text-sm text-muted-foreground">
                    {new Date(entry.created_at).toLocaleString()} · {entry.records_synced} records
                  </p>
                </div>
                {entry.error !== null && (
                  <span className="text-sm text-destructive">{entry.error}</span>
                )}
              </li>
            ))}
          </ul>
        </Card>
      )}
    </div>
  );
}
