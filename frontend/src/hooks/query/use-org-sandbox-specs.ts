import { useQuery } from "@tanstack/react-query";
import { orgSandboxSpecsService } from "#/api/sandbox-specs-service/org-sandbox-specs-service.api";
import { useSelectedOrganizationId } from "#/context/use-selected-organization";

export const ORG_SANDBOX_SPECS_QUERY_KEY = "org-sandbox-specs";

export const ORG_SANDBOX_SPEC_LIMITS_QUERY_KEY = [
  "super-admin",
  "org-sandbox-spec-limits",
];

/** The selected organization's own sandbox specs, with the limits on them. */
export const useOrgSandboxSpecs = () => {
  const { organizationId } = useSelectedOrganizationId();

  return useQuery({
    queryKey: [ORG_SANDBOX_SPECS_QUERY_KEY, organizationId],
    queryFn: () => orgSandboxSpecsService.list(organizationId!),
    enabled: !!organizationId,
  });
};

/** The limits a Super Admin sets on the sandbox specs Org Admins manage. */
export const useOrgSandboxSpecLimits = () =>
  useQuery({
    queryKey: ORG_SANDBOX_SPEC_LIMITS_QUERY_KEY,
    queryFn: () => orgSandboxSpecsService.getLimits(),
  });
