import { useQuery } from "@tanstack/react-query";
import { orgSandboxAccessService } from "#/api/sandbox-specs-service/org-sandbox-access-service.api";
import { useSelectedOrganizationId } from "#/context/use-selected-organization";

export const ORG_SANDBOX_ACCESS_QUERY_KEY = "org-sandbox-access";

/** The selected organization's granted sandbox specs and what it allows. */
export const useOrgSandboxAccess = () => {
  const { organizationId } = useSelectedOrganizationId();

  return useQuery({
    queryKey: [ORG_SANDBOX_ACCESS_QUERY_KEY, organizationId],
    queryFn: () => orgSandboxAccessService.get(organizationId!),
    enabled: !!organizationId,
  });
};
