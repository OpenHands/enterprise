import { useQuery } from "@tanstack/react-query";
import { sandboxSpecsService } from "#/api/sandbox-specs-service/sandbox-specs-service.api";

const SANDBOX_PROVIDERS_QUERY_KEY = ["super-admin", "sandbox-providers"];

export const useSandboxProviders = () =>
  useQuery({
    queryKey: SANDBOX_PROVIDERS_QUERY_KEY,
    queryFn: () => sandboxSpecsService.listSandboxProviders(),
    // Deployment configuration: it changes only when the app restarts.
    staleTime: 5 * 60 * 1000,
  });

/** How many sandboxes a provider that gets no new ones still has. */
export const useSandboxProviderCount = (provider: string) =>
  useQuery({
    queryKey: [...SANDBOX_PROVIDERS_QUERY_KEY, provider, "count"],
    queryFn: () => sandboxSpecsService.countSandboxes(provider),
    retry: false,
    meta: { disableToast: true },
  });
