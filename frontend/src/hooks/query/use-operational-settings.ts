import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { superAdminService } from "#/api/super-admin-service/super-admin-service.api";

const queryKey = ["super-admin", "operational-settings"];

export function useOperationalSettings() {
  return useQuery({
    queryKey,
    queryFn: superAdminService.getOperationalSettings,
    meta: { disableToast: true },
  });
}

export function useAutomationDeploymentTimeouts(enabled: boolean) {
  return useQuery({
    queryKey: ["super-admin", "automation-deployment-timeouts"],
    queryFn: superAdminService.getAutomationDeploymentTimeouts,
    enabled,
    meta: { disableToast: true },
  });
}

export function useUpdateOperationalSettings() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: superAdminService.updateOperationalSettings,
    onSuccess: (value) => {
      queryClient.setQueryData(queryKey, value);
      return queryClient.invalidateQueries({ queryKey });
    },
    meta: { disableToast: true },
  });
}
