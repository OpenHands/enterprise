import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { proxyAllowlistService } from "#/api/proxy-allowlist-service/proxy-allowlist-service.api";

export const PROXY_ALLOWLIST_QUERY_KEY = ["super-admin", "proxy-allowlist"];

export const useSuperAdminProxyAllowlist = (
  params: Parameters<typeof proxyAllowlistService.listEntries>[0] = {},
) =>
  useQuery({
    queryKey: [...PROXY_ALLOWLIST_QUERY_KEY, params],
    queryFn: () => proxyAllowlistService.listEntries(params),
    placeholderData: keepPreviousData,
  });
