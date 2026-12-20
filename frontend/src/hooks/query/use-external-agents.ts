import { keepPreviousData, useQuery } from "@tanstack/react-query";
import {
  externalAgentsService,
  type ExternalAgentGrantQuery,
} from "#/api/organization-service/external-agents.api";
import { useSelectedOrganizationId } from "#/context/use-selected-organization";
import { useConfig } from "#/hooks/query/use-config";

export const EXTERNAL_AGENTS_QUERY_KEY = "external-agents";

/**
 * The selected organization's external agent policy. Off, and not fetched,
 * until the instance switch (``enable_external_mcp``) is on.
 */
export const useExternalAgents = () => {
  const { organizationId } = useSelectedOrganizationId();
  const { data: config } = useConfig();

  return useQuery({
    queryKey: [EXTERNAL_AGENTS_QUERY_KEY, organizationId, "policy"],
    queryFn: () => externalAgentsService.get(organizationId!),
    enabled:
      !!organizationId && config?.feature_flags?.enable_external_mcp === true,
  });
};

/** One page of connected agents: the caller's own (``mine``) or the whole org's (``org``). */
export const useExternalAgentGrants = (query: ExternalAgentGrantQuery) => {
  const { organizationId } = useSelectedOrganizationId();

  return useQuery({
    queryKey: [EXTERNAL_AGENTS_QUERY_KEY, organizationId, "grants", query],
    queryFn: () => externalAgentsService.listGrants(organizationId!, query),
    enabled: !!organizationId,
    placeholderData: keepPreviousData,
  });
};
