/**
 * When a sync job is still worth watching.
 *
 * Extracted from the hook and the screen because both have to agree, and
 * because getting it wrong is invisible: a status the UI does not recognise as
 * terminal leaves the browser polling a finished job forever, and one it treats
 * as terminal too early stops the progress counter mid-import.
 *
 * `PARTIAL` is terminal. It carries a real outcome -- checkpointed work, or a
 * run the per-connection lock skipped because another sync was already doing
 * exactly this -- and in neither case will anything touch the row again.
 */

/** The statuses a worker may still advance. Everything else is final. */
export const ACTIVE_SYNC_STATUSES = ["QUEUED", "RUNNING"] as const;

export function isSyncJobActive(status: string | null | undefined): boolean {
  return status === "QUEUED" || status === "RUNNING";
}
