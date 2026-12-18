import { useQuery } from "@tanstack/react-query";
import { serviceAccountsService } from "#/api/organization-service/service-accounts.api";
import { useSelectedOrganizationId } from "#/context/use-selected-organization";
import { SERVICE_ACCOUNTS_QUERY_KEY } from "./use-service-accounts";

export const serviceAccountGitConnectionQueryKey = (
  organizationId: string | null,
  saId: string,
) => [SERVICE_ACCOUNTS_QUERY_KEY, organizationId, saId, "git-connection"];

export const useServiceAccountGitConnection = (saId: string) => {
  const { organizationId } = useSelectedOrganizationId();

  return useQuery({
    queryKey: serviceAccountGitConnectionQueryKey(organizationId, saId),
    queryFn: () =>
      serviceAccountsService.getGitConnection(organizationId!, saId),
    enabled: !!organizationId,
  });
};
