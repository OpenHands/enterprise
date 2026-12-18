import {
  InfiniteData,
  useInfiniteQuery,
  useQuery,
} from "@tanstack/react-query";
import {
  AuditEventFilters,
  AuditEventPage,
  auditEventsService,
} from "#/api/organization-service/audit-events.api";
import { useSelectedOrganizationId } from "#/context/use-selected-organization";
import { ORG_SECRETS_QUERY_KEY } from "#/hooks/query/use-get-secrets";

export const AUDIT_EVENTS_QUERY_KEY = "audit-events";

export const AUDIT_LOG_RETENTION_QUERY_KEY = ["audit-log-retention"];

/** How many days audit events are kept, as a Super Admin set it. */
export const useAuditLogRetention = () =>
  useQuery({
    queryKey: AUDIT_LOG_RETENTION_QUERY_KEY,
    queryFn: () => auditEventsService.getRetention(),
  });

/** Audit events of the selected organization, newest first, one page at a time. */
export const useAuditEvents = (filters: AuditEventFilters) => {
  const { organizationId } = useSelectedOrganizationId();

  return useInfiniteQuery<
    AuditEventPage,
    Error,
    InfiniteData<AuditEventPage>,
    [string, string | null, AuditEventFilters],
    string | null
  >({
    queryKey: [AUDIT_EVENTS_QUERY_KEY, organizationId, filters],
    queryFn: ({ pageParam }) =>
      auditEventsService.list(organizationId!, filters, pageParam),
    getNextPageParam: (lastPage) => lastPage.next_page_id,
    initialPageParam: null,
    enabled: !!organizationId,
  });
};

/**
 * Who created each secret of the selected organization and who changed it
 * last. The key starts like the one of the organization's secrets, so a change
 * to a secret loads both again.
 */
export const useOrgSecretAuditSummaries = ({
  enabled,
}: {
  enabled: boolean;
}) => {
  const { organizationId } = useSelectedOrganizationId();

  return useQuery({
    queryKey: [ORG_SECRETS_QUERY_KEY, organizationId, "audit-summaries"],
    queryFn: () => auditEventsService.listSecretSummaries(organizationId!),
    enabled: enabled && !!organizationId,
  });
};

/**
 * The newest `action` that went through in the history of the organization
 * secret that is named `name` now, or null when it has none.
 */
export const useSecretHistoryEvent = (name: string, action: string) => {
  const { organizationId } = useSelectedOrganizationId();
  const filters = { secret_history: name, action, outcome: "success" };

  return useQuery({
    queryKey: [AUDIT_EVENTS_QUERY_KEY, organizationId, "newest", filters],
    queryFn: async () => {
      const page = await auditEventsService.list(
        organizationId!,
        filters,
        null,
        1,
      );
      return page.items[0] ?? null;
    },
    enabled: !!organizationId,
  });
};

/** Audit events of the whole instance, newest first. For a Super Admin. */
export const useInstanceAuditEvents = (filters: AuditEventFilters) =>
  useInfiniteQuery<
    AuditEventPage,
    Error,
    InfiniteData<AuditEventPage>,
    [string, string, AuditEventFilters],
    string | null
  >({
    queryKey: [AUDIT_EVENTS_QUERY_KEY, "instance", filters],
    queryFn: ({ pageParam }) => auditEventsService.listAll(filters, pageParam),
    getNextPageParam: (lastPage) => lastPage.next_page_id,
    initialPageParam: null,
  });
