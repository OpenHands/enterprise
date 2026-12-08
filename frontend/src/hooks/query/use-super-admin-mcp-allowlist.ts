import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { mcpAllowlistService } from "#/api/mcp-allowlist-service/mcp-allowlist-service.api";

export const MCP_ALLOWLIST_QUERY_KEY = ["super-admin", "mcp-allowlist"];

export const useSuperAdminMcpAllowlist = (
  params: Parameters<typeof mcpAllowlistService.listEntries>[0] = {},
) =>
  useQuery({
    queryKey: [...MCP_ALLOWLIST_QUERY_KEY, params],
    queryFn: () => mcpAllowlistService.listEntries(params),
    placeholderData: keepPreviousData,
  });
