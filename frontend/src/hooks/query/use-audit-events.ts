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
