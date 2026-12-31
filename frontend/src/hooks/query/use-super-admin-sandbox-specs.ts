import { useQuery } from "@tanstack/react-query";
import { sandboxSpecsService } from "#/api/sandbox-specs-service/sandbox-specs-service.api";
import type { SandboxSpecList } from "#/api/sandbox-specs-service/sandbox-specs.types";
import { useSandboxSpecProvider } from "#/hooks/use-sandbox-spec-provider";

export const SANDBOX_SPECS_QUERY_KEY = ["super-admin", "sandbox-specs"];

const BUILD_POLL_INTERVAL_MS = 5000;

const isBuilding = (list: SandboxSpecList | undefined) =>
  list?.provider === "opensandbox" &&
  list.configs.some((spec) => !spec.build || spec.build.state === "building");

export const useSuperAdminSandboxSpecAccess = (name: string) => {
  const { provider } = useSandboxSpecProvider();
  return useQuery({
    queryKey: [...SANDBOX_SPECS_QUERY_KEY, name, "access", provider],
    queryFn: () => sandboxSpecsService.getSandboxSpecAccess(name, provider),
  });
};

export const useSuperAdminEgressGroups = () =>
  useQuery({
    queryKey: [...SANDBOX_SPECS_QUERY_KEY, "egress-groups"],
    queryFn: () => sandboxSpecsService.getEgressGroups(),
    // Deployment configuration: it changes only when runtime-api restarts.
    staleTime: 5 * 60 * 1000,
    retry: false,
  });

export const useSuperAdminSandboxSpecs = () => {
  const { provider } = useSandboxSpecProvider();
  return useQuery({
    queryKey: [...SANDBOX_SPECS_QUERY_KEY, "list", provider],
    queryFn: () => sandboxSpecsService.listSandboxSpecs(provider),
    refetchInterval: (query) =>
      isBuilding(query.state.data) ? BUILD_POLL_INTERVAL_MS : false,
  });
};
