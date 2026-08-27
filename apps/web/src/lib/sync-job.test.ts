/**
 * When the browser stops watching a sync job.
 *
 * This is the client half of F1. The server now guarantees that the job the API
 * returned is the job the worker executes, and that every worker exit path --
 * including refusing the run because another sync holds the connection lock --
 * leaves that row in a terminal state. This predicate is what turns that
 * guarantee into a UI that actually stops spinning.
 */
import { describe, expect, it } from "vitest";

import { ACTIVE_SYNC_STATUSES, isSyncJobActive } from "./sync-job";

describe("isSyncJobActive", () => {
  it("keeps polling while the worker may still advance the job", () => {
    expect(isSyncJobActive("QUEUED")).toBe(true);
    expect(isSyncJobActive("RUNNING")).toBe(true);
  });

  it("stops on every terminal status", () => {
    for (const status of ["SUCCEEDED", "PARTIAL", "FAILED"]) {
      expect(isSyncJobActive(status)).toBe(false);
    }
  });

  it("treats PARTIAL as finished", () => {
    // The lock-contention path closes a skipped run as PARTIAL. Reading that as
    // "still going" would leave "Importing… 0 records so far" on screen for a
    // job nothing will ever touch again -- the exact symptom F1 was reported as.
    expect(isSyncJobActive("PARTIAL")).toBe(false);
  });

  it("does not poll before the first response has arrived", () => {
    expect(isSyncJobActive(undefined)).toBe(false);
    expect(isSyncJobActive(null)).toBe(false);
  });

  it("does not poll on a status it does not recognise", () => {
    // Fail closed: an unknown status must not become an endless poll loop.
    expect(isSyncJobActive("SOMETHING_NEW")).toBe(false);
    expect(isSyncJobActive("")).toBe(false);
  });

  it("agrees with the exported list of active statuses", () => {
    for (const status of ACTIVE_SYNC_STATUSES) {
      expect(isSyncJobActive(status)).toBe(true);
    }
  });
});
