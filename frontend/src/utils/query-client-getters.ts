import type { WebClientConfig } from "#/api/option-service/option.types";
import { QUERY_KEYS } from "#/hooks/query/query-keys";
import { queryClient } from "#/query-client-config";
import { OrganizationMember } from "#/types/org";

export const getAgentCanvasExtraMountsFromQueryClient = () =>
  queryClient.getQueryData<WebClientConfig>(QUERY_KEYS.WEB_CLIENT_CONFIG)
    ?.agent_canvas_extra_mounts ?? [];

export const getMeFromQueryClient = (orgId: string | null) =>
  queryClient.getQueryData<OrganizationMember>(["organizations", orgId, "me"]);
