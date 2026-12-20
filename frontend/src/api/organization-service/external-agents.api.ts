import { openHands } from "../open-hands-axios";

export type ExternalAgentClientId = "claude-code" | "codex" | "chatgpt";

/** What an organization admin controls (``PUT .../external-agents``). */
export interface ExternalAgentsPolicy {
  enabled: boolean;
  clients: ExternalAgentClientId[];
}

/** The policy as any member sees it, plus what is specific to the caller. */
export interface ExternalAgentsOrgState extends ExternalAgentsPolicy {
  /** Null when the app has no public URL to connect to. */
  mcp_url: string | null;
}

export interface ExternalAgentGrant {
  id: string;
  user_email: string;
  client_id: ExternalAgentClientId;
  created_at: string;
  last_used_at: string;
}

export type ExternalAgentGrantScope = "mine" | "org";

export interface ExternalAgentGrantQuery {
  scope: ExternalAgentGrantScope;
  page?: number;
  limit?: number;
  /** Matches the member's email, case-insensitively. Org scope only. */
  email?: string;
  /** Org scope only. */
  client?: ExternalAgentClientId;
}

export interface ExternalAgentGrantPage {
  items: ExternalAgentGrant[];
  /** Grants matching the filters, across all pages. */
  total: number;
}

const basePath = (orgId: string) =>
  `/api/organizations/${orgId}/external-agents`;

/**
 * External agent access for one organization. Reading the state and the
 * caller's own grants needs membership. Changing the policy and listing or
 * revoking other members' grants needs `edit_org_settings`.
 */
export const externalAgentsService = {
  get: async (orgId: string): Promise<ExternalAgentsOrgState> => {
    const { data } = await openHands.get<ExternalAgentsOrgState>(
      basePath(orgId),
    );
    return data;
  },

  update: async (
    orgId: string,
    policy: ExternalAgentsPolicy,
  ): Promise<ExternalAgentsOrgState> => {
    const { data } = await openHands.put<ExternalAgentsOrgState>(
      basePath(orgId),
      policy,
    );
    return data;
  },

  listGrants: async (
    orgId: string,
    query: ExternalAgentGrantQuery,
  ): Promise<ExternalAgentGrantPage> => {
    const { scope, ...params } = query;
    const { data } = await openHands.get<ExternalAgentGrantPage>(
      `${basePath(orgId)}/grants${scope === "mine" ? "/mine" : ""}`,
      { params },
    );
    return data;
  },

  revokeGrant: async (orgId: string, grantId: string): Promise<void> => {
    await openHands.delete(
      `${basePath(orgId)}/grants/${encodeURIComponent(grantId)}`,
    );
  },

  revokeAllGrants: async (orgId: string): Promise<void> => {
    await openHands.delete(`${basePath(orgId)}/grants`);
  },
};
