import { useQuery } from "@tanstack/react-query";
import { sandboxSpecsService } from "#/api/sandbox-specs-service/sandbox-specs-service.api";

export const SANDBOX_SPECS_QUERY_KEY = ["super-admin", "sandbox-specs"];

export const sandboxSpecAccessQueryKey = (name: string) => [
  ...SANDBOX_SPECS_QUERY_KEY,
  name,
  "access",
];

export const useSuperAdminSandboxSpecAccess = (name: string) =>
  useQuery({
    queryKey: sandboxSpecAccessQueryKey(name),
    queryFn: () => sandboxSpecsService.getSandboxSpecAccess(name),
  });

export const useSuperAdminEgressGroups = () =>
  useQuery({
    queryKey: [...SANDBOX_SPECS_QUERY_KEY, "egress-groups"],
    queryFn: () => sandboxSpecsService.getEgressGroups(),
    // Deployment configuration: it changes only when runtime-api restarts.
    staleTime: 5 * 60 * 1000,
    retry: false,
  });

export const useSuperAdminSandboxSpecs = () =>
  useQuery({
    queryKey: SANDBOX_SPECS_QUERY_KEY,
    queryFn: () => sandboxSpecsService.listSandboxSpecs(),
  });
