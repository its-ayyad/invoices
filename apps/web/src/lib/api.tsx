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
    // While a sync is live this endpoint is the progress feed -- including for
    // the automatic first import, which the browser never got a job id for.
    // It stops on its own the moment the job leaves QUEUED/RUNNING.
    refetchInterval: (query) =>
      isSyncJobActive(query.state.data?.accounting?.active_sync_job?.status) ? 2000 : false,
    // Never serve a cached page while an import is running: the counts on it
    // are already wrong by the time they render.
    staleTime: 0,
  });
}

/**
 * Refresh everything a finished import invalidates.
 *
 * Called once when a sync reaches a terminal state. The ledger endpoints are
 * separate queries, and leaving them cached would show a "complete" banner over
 * pre-import numbers.
 */
export function useRefreshAfterSync() {
  const queryClient = useQueryClient();
  return React.useCallback(() => {
    for (const key of [
      ["integrations"],
      ["sync-history"],
      ["receivables"],
      ["invoices"],
      ["customers"],
    ]) {
      void queryClient.invalidateQueries({ queryKey: key });
    }
  }, [queryClient]);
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

// --- Receivables (Phase 3) --------------------------------------------------

export type Summary = components["schemas"]["SummaryResponse"];
export type Aging = components["schemas"]["AgingListResponse"];
export type Invoice = components["schemas"]["InvoiceResponse"];
export type InvoiceDetail = components["schemas"]["InvoiceDetailResponse"];
export type InvoicePage = components["schemas"]["InvoiceListResponse"];
export type Customer = components["schemas"]["CustomerResponse"];
export type CustomerDetail = components["schemas"]["CustomerDetailResponse"];
export type CustomerPage = components["schemas"]["CustomerListResponse"];
export type PaymentPage = components["schemas"]["PaymentListResponse"];
export type Attention = components["schemas"]["AttentionResponse"];

/** Filters the invoice list understands. Mirrors the server's allowlist. */
export interface InvoiceFilters {
  status?: string | undefined;
  customer_id?: string | undefined;
  search?: string | undefined;
  min_amount?: string | undefined;
  currency?: string | undefined;
  sort?: string | undefined;
  limit?: number | undefined;
  cursor?: string | undefined;
}

function query(filters: Record<string, unknown>): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(filters)) {
    if (value !== undefined && value !== null && value !== "") params.set(key, String(value));
  }
  const encoded = params.toString();
  return encoded ? `?${encoded}` : "";
}

export function useSummary() {
  const api = useApi();
  return useQuery({
    queryKey: ["receivables", "summary"],
    queryFn: () => api.get<Summary>("/api/v1/invoices/summary"),
  });
}

export function useAging() {
  const api = useApi();
  return useQuery({
    queryKey: ["receivables", "aging"],
    queryFn: () => api.get<Aging>("/api/v1/invoices/aging"),
  });
}

export function useAttention(limit = 10) {
  const api = useApi();
  return useQuery({
    queryKey: ["receivables", "attention", limit],
    queryFn: () => api.get<Attention>(`/api/v1/receivables/attention${query({ limit })}`),
  });
}

export function useInvoices(filters: InvoiceFilters) {
  const api = useApi();
  return useQuery({
    // The cursor is deliberately part of the key: a page is a distinct
    // resource, and reusing a cached page under a changed filter would show
    // rows the filter excludes.
    queryKey: ["invoices", filters],
    queryFn: () => api.get<InvoicePage>(`/api/v1/invoices${query({ ...filters })}`),
  });
}

export function useInvoice(invoiceId: string) {
  const api = useApi();
  return useQuery({
    queryKey: ["invoice", invoiceId],
    queryFn: () => api.get<InvoiceDetail>(`/api/v1/invoices/${invoiceId}`),
    enabled: invoiceId !== "",
  });
}

export function useCustomers(filters: {
  search?: string | undefined;
  sort?: string | undefined;
  cursor?: string | undefined;
}) {
  const api = useApi();
  return useQuery({
    queryKey: ["customers", filters],
    queryFn: () => api.get<CustomerPage>(`/api/v1/customers${query({ ...filters })}`),
  });
}

export function useCustomer(customerId: string) {
  const api = useApi();
  return useQuery({
    queryKey: ["customer", customerId],
    queryFn: () => api.get<CustomerDetail>(`/api/v1/customers/${customerId}`),
    enabled: customerId !== "",
  });
}

export function useCustomerInvoices(customerId: string, cursor?: string | undefined) {
  const api = useApi();
  return useQuery({
    queryKey: ["customer-invoices", customerId, cursor],
    queryFn: () =>
      api.get<InvoicePage>(`/api/v1/customers/${customerId}/invoices${query({ cursor })}`),
    enabled: customerId !== "",
  });
}

export function useCustomerPayments(customerId: string, cursor?: string | undefined) {
  const api = useApi();
  return useQuery({
    queryKey: ["customer-payments", customerId, cursor],
    queryFn: () =>
      api.get<PaymentPage>(`/api/v1/customers/${customerId}/payments${query({ cursor })}`),
    enabled: customerId !== "",
  });
}

// --- Collection intelligence (Phase 4) --------------------------------------

export type Recommendation = components["schemas"]["RecommendationResponse"];
export type RecommendationList = components["schemas"]["RecommendationListResponse"];
export type CollectionActionRecord = components["schemas"]["CollectionActionResponse"];

/**
 * The Action Center feed.
 *
 * A plain read. Nothing here generates a recommendation -- generation is a
 * background task, so refreshing this page can never call a model or spend an
 * organization's budget.
 */
export function useRecommendations() {
  const api = useApi();
  return useQuery({
    queryKey: ["recommendations"],
    queryFn: () => api.get<RecommendationList>("/api/v1/recommendations"),
  });
}

/**
 * Approve a recommendation, carrying whatever the user edited.
 *
 * The edited text is what gets recorded, not the AI draft: the record of what a
 * person signed off on has to survive independently of what was proposed.
 */
export function useApproveRecommendation() {
  const api = useApi();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      id,
      subject,
      body,
    }: {
      id: string;
      subject?: string | undefined;
      body?: string | undefined;
    }) =>
      api.post<CollectionActionRecord>(`/api/v1/recommendations/${id}/approve`, {
        body: { edited_subject: subject ?? null, edited_body: body ?? null },
      }),
    onSuccess: () => invalidateActionCenter(queryClient),
  });
}

export function useResolveRecommendation(kind: "skip" | "dismiss") {
  const api = useApi();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      api.post<Recommendation>(`/api/v1/recommendations/${id}/${kind}`),
    onSuccess: () => invalidateActionCenter(queryClient),
  });
}

export function useRegenerateRecommendation() {
  const api = useApi();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (invoiceId: string) =>
      api.post<void>(`/api/v1/recommendations/invoices/${invoiceId}/regenerate`),
    // 202: the work is queued, not done. The feed is invalidated so the next
    // visit reads whatever the worker wrote, rather than a stale card.
    onSuccess: () => invalidateActionCenter(queryClient),
  });
}

function invalidateActionCenter(queryClient: ReturnType<typeof useQueryClient>) {
  for (const key of [["recommendations"], ["receivables"], ["invoices"]]) {
    void queryClient.invalidateQueries({ queryKey: key });
  }
}
