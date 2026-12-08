import { InfiniteData, useInfiniteQuery } from "@tanstack/react-query";
import {
  AuditEventPage,
  auditEventsService,
} from "#/api/organization-service/audit-events.api";
import { useSelectedOrganizationId } from "#/context/use-selected-organization";

export const AUDIT_EVENTS_QUERY_KEY = "audit-events";

/** Audit events of the selected organization, newest first, one page at a time. */
export const useAuditEvents = () => {
  const { organizationId } = useSelectedOrganizationId();

  return useInfiniteQuery<
    AuditEventPage,
    Error,
    InfiniteData<AuditEventPage>,
    [string, string | null],
    string | null
  >({
    queryKey: [AUDIT_EVENTS_QUERY_KEY, organizationId],
    queryFn: ({ pageParam }) =>
      auditEventsService.list(organizationId!, pageParam),
    getNextPageParam: (lastPage) => lastPage.next_page_id,
    initialPageParam: null,
    enabled: !!organizationId,
  });
};
