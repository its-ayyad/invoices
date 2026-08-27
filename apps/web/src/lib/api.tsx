"use client";

/**
 * The web client's single door to the API.
 *
 * Every request goes through `@chase/api-client`, which is generated from the
 * FastAPI OpenAPI schema. Nothing here hand-writes a URL shape or a response
 * type: if the backend changes, `make gen-client` regenerates the types and
 * `tsc` fails here rather than a user finding out at runtime.
 *
 * `getToken` is Clerk's, and it is called per request rather than cached in a
 * closure -- Clerk session tokens are short-lived and refreshed on demand, so a
 * captured string would start returning 401s about a minute in.
 */

import { ApiError, ChaseClient } from "@chase/api-client";
import { useAuth } from "@clerk/nextjs";
import {
  QueryClient,
  QueryClientProvider,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import * as React from "react";

import { isSyncJobActive } from "@/lib/sync-job";

import type { components } from "@chase/api-client";

export type Me = components["schemas"]["MeResponse"];
export type Organization = components["schemas"]["OrganizationResponse"];
export type Membership = components["schemas"]["MembershipResponse"];
export type Invitation = components["schemas"]["InvitationResponse"];
export type Integrations = components["schemas"]["IntegrationsStatusResponse"];
export type AccountingConnection = components["schemas"]["AccountingConnectionResponse"];
export type SyncJob = components["schemas"]["SyncJobResponse"];

const API_URL = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

export function useApi(): ChaseClient {
  const { getToken } = useAuth();
  return React.useMemo(
    () => new ChaseClient({ baseUrl: API_URL, getToken: () => getToken() }),
    [getToken],
  );
}

export function Providers({ children }: { children: React.ReactNode }) {
  const [queryClient] = React.useState(
    () =>
      new QueryClient({
        defaultOptions: {
          queries: {
            staleTime: 30_000,
            retry: (failureCount, error) => {
              // Never retry a rejection the server meant: a 401, 403, 404, or
              // 409 will say the same thing three times, more slowly. Retrying
              // ONBOARDING_REQUIRED in particular would delay the redirect that
              // is the correct response to it.
              if (error instanceof ApiError && error.status < 500) return false;
              return failureCount < 2;
            },
          },
        },
      }),
  );

  return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
}

export function useMe() {
  const api = useApi();
  return useQuery({
    queryKey: ["me"],
    queryFn: () => api.get<Me>("/api/v1/me"),
  });
}

export function useMembers() {
  const api = useApi();
  return useQuery({
    queryKey: ["members"],
    queryFn: () => api.get<{ data: Membership[] }>("/api/v1/memberships"),
  });
}

export function useInvitations() {
  const api = useApi();
  return useQuery({
    queryKey: ["invitations"],
    queryFn: () => api.get<{ data: Invitation[] }>("/api/v1/memberships/invitations"),
  });
}

export function useCreateOrganization() {
  const api = useApi();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: { name: string; timezone: string; currency: string }) =>
      api.post<Organization>("/api/v1/organizations", { body }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["me"] }),
  });
}

export function useInviteMember() {
  const api = useApi();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: { email: string; role: "ADMIN" | "MEMBER" }) =>
      api.post<Invitation>("/api/v1/memberships/invitations", { body }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["invitations"] }),
  });
}

export function useRevokeInvitation() {
  const api = useApi();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.delete<void>(`/api/v1/memberships/invitations/${id}`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["invitations"] }),
  });
}

export function useRemoveMember() {
  const api = useApi();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.delete<void>(`/api/v1/memberships/${id}`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["members"] }),
  });
}

export function useChangeRole() {
  const api = useApi();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, role }: { id: string; role: "ADMIN" | "MEMBER" }) =>
      api.patch<Membership>(`/api/v1/memberships/${id}`, { body: { role } }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["members"] }),
  });
}

export function useAcceptInvitation() {
  const api = useApi();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (token: string) =>
      api.post<Membership>("/api/v1/memberships/invitations/accept", {
        body: { token },
      }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["me"] }),
  });
}

/** Turn any thrown value into something safe to render. */
export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof Error) return error.message;
  return "Something went wrong.";
}

export { ApiError };

// --- Integrations (Phase 2) -------------------------------------------------

export function useIntegrations() {
  const api = useApi();
  return useQuery({
    queryKey: ["integrations"],
    queryFn: () => api.get<Integrations>("/api/v1/integrations"),
  });
}

export function useConnectQuickBooks() {
  const api = useApi();
  return useMutation({
    mutationFn: () =>
      api.post<{ authorization_url: string }>(
        "/api/v1/integrations/accounting/quickbooks/connect",
      ),
    onSuccess: (data) => {
      // A full navigation, not a fetch: consent happens on Intuit's own origin
      // and must be visible to the user, who has to see what they are granting.
      window.location.href = data.authorization_url;
    },
  });
}

export function useDisconnectAccounting() {
  const api = useApi();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<void>("/api/v1/integrations/accounting/disconnect"),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["integrations"] }),
  });
}

export function useTriggerSync() {
  const api = useApi();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (full: boolean) =>
      api.post<SyncJob>("/api/v1/integrations/accounting/sync", { body: { full } }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["integrations"] }),
  });
}

/**
 * Poll one sync job until it reaches a terminal state.
 *
 * A ledger import takes minutes, so the API returns a job id rather than
 * blocking. Polling stops on its own once the job finishes, so a user who
 * leaves the tab open does not keep hitting the API forever.
 */
export function useSyncJob(jobId: string | null) {
  const api = useApi();
  return useQuery({
    queryKey: ["sync-job", jobId],
    queryFn: () => api.get<SyncJob>(`/api/v1/integrations/accounting/sync/${jobId}`),
    enabled: jobId !== null,
    refetchInterval: (query) =>
      isSyncJobActive(query.state.data?.status) ? 2000 : false,
  });
}

export function useSyncHistory() {
  const api = useApi();
  return useQuery({
    queryKey: ["sync-history"],
    queryFn: () => api.get<{ data: SyncJob[] }>("/api/v1/integrations/accounting/sync/history"),
  });
}
