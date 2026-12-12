import { useMutation, useQueryClient } from "@tanstack/react-query";
import { auditEventsService } from "#/api/organization-service/audit-events.api";
import { AUDIT_LOG_RETENTION_QUERY_KEY } from "#/hooks/query/use-audit-events";

/** Saves how many days audit events are kept. Super Admins only. */
export const useUpdateAuditLogRetention = () => {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (retentionDays: number) =>
      auditEventsService.updateRetention({ retention_days: retentionDays }),
    onSuccess: (retention) => {
      queryClient.setQueryData(AUDIT_LOG_RETENTION_QUERY_KEY, retention);
    },
  });
};
