import {
  PendingInvitationsPage,
  BatchInvitationResult,
  GitOrgClaim,
  Organization,
  CreateOrganizationRequest,
  OrganizationMember,
  OrganizationMembersPage,
  OrganizationUserRole,
  UpdateOrganizationMemberParams,
} from "#/types/org";
import { Settings, MarketplaceRegistration, Provider } from "#/types/settings";
import { openHands } from "../open-hands-axios";
import {
  CustomSecretPage,
  SecretDeliverySettings,
} from "#/api/secrets-service.types";
import {
  OrgMcpServerCreate,
  OrgMcpServerPage,
  OrgMcpServerUpdate,
} from "#/api/org-mcp-servers.types";
import { randomUUID } from "#/utils/random-uuid";

type OrganizationSettingsResponse = Pick<
  Settings,
  | "agent_settings"
  | "conversation_settings"
  | "search_api_key"
  | "llm_api_key_set"
  | "require_verification_confirmation"
>;

export type OrganizationAppSettingsResponse = {
  enable_proactive_conversation_starters: boolean;
  max_budget_per_task: number | null;
  registered_marketplaces: MarketplaceRegistration[];
  updated_at: string | null;
};

export type OrganizationAppSettingsUpdate = {
  enable_proactive_conversation_starters?: boolean;
  max_budget_per_task?: number | null;
  registered_marketplaces?: MarketplaceRegistration[] | null;
  /** For optimistic locking - must match current updated_at */
  last_known_updated_at?: string | null;
};

export const organizationService = {
  getMe: async ({ orgId }: { orgId: string }) => {
    const { data } = await openHands.get<OrganizationMember>(
      `/api/organizations/${orgId}/me`,
    );

    return data;
  },

  getOrganizations: async (): Promise<{
    items: Organization[];
    currentOrgId: string | null;
    // Install-wide: unclaimed Git events currently route to the default org.
    defaultOrgFallbackActive?: boolean;
  }> => {
    const { data } = await openHands.get<{
      items: Organization[];
      current_org_id: string | null;
      default_org_fallback_active?: boolean;
    }>("/api/organizations");
    return {
      items: data?.items || [],
      currentOrgId: data?.current_org_id || null,
      defaultOrgFallbackActive: data?.default_org_fallback_active,
    };
  },

  createOrganization: async (payload: CreateOrganizationRequest) => {
    const { data } = await openHands.post<Organization>(
      "/api/organizations",
      payload,
    );
    return data;
  },

  updateOrganization: async ({
    orgId,
    ...update
  }: {
    orgId: string;
    name?: string;
    enable_shared_conversation_discovery?: boolean;
    enable_all_hands_mode?: boolean;
    /** An empty string clears the default. */
    default_sandbox_spec_name?: string;
  }) => {
    const { data } = await openHands.patch<Organization>(
      `/api/organizations/${orgId}`,
      update,
    );
    return data;
  },

  deleteOrganization: async ({ orgId }: { orgId: string }) => {
    await openHands.delete(`/api/organizations/${orgId}`);
  },

  getOrganizationMembers: async ({
    orgId,
    page = 1,
    limit = 10,
    email,
  }: {
    orgId: string;
    page?: number;
    limit?: number;
    email?: string;
  }) => {
    const params = new URLSearchParams();

    const offset = (page - 1) * limit;
    params.set("page_id", String(offset));
    params.set("limit", String(limit));

    if (email) {
      params.set("email", email);
    }

    const { data } = await openHands.get<OrganizationMembersPage>(
      `/api/organizations/${orgId}/members?${params.toString()}`,
    );

    return data;
  },

  getOrganizationMembersCount: async ({
    orgId,
    email,
  }: {
    orgId: string;
    email?: string;
  }) => {
    const params = new URLSearchParams();

    if (email) {
      params.set("email", email);
    }

    const { data } = await openHands.get<number>(
      `/api/organizations/${orgId}/members/count?${params.toString()}`,
    );

    return data;
  },

  getOrganizationPaymentInfo: async ({ orgId }: { orgId: string }) => {
    const { data } = await openHands.get<{
      cardNumber: string;
    }>(`/api/organizations/${orgId}/payment`);
    return data;
  },

  updateMember: async ({
    orgId,
    userId,
    ...updateData
  }: {
    orgId: string;
    userId: string;
  } & UpdateOrganizationMemberParams) => {
    const { data } = await openHands.patch(
      `/api/organizations/${orgId}/members/${userId}`,
      updateData,
    );

    return data;
  },

  removeMember: async ({
    orgId,
    userId,
  }: {
    orgId: string;
    userId: string;
  }) => {
    await openHands.delete(`/api/organizations/${orgId}/members/${userId}`);
  },

  inviteMembers: async ({
    orgId,
    emails,
    role = "member",
  }: {
    orgId: string;
    emails: string[];
    role?: OrganizationUserRole;
  }) => {
    const { data } = await openHands.post<BatchInvitationResult>(
      `/api/organizations/${orgId}/members/invite`,
      {
        emails,
        role,
      },
    );

    return data;
  },

  getPendingInvitations: async ({ orgId }: { orgId: string }) => {
    const { data } = await openHands.get<PendingInvitationsPage>(
      `/api/organizations/${orgId}/members/invite`,
    );

    return data;
  },

  revokeInvitation: async ({
    orgId,
    invitationId,
  }: {
    orgId: string;
    invitationId: number;
  }) => {
    await openHands.delete(
      `/api/organizations/${orgId}/members/invite/${invitationId}`,
    );
  },

  switchOrganization: async ({ orgId }: { orgId: string }) => {
    const { data } = await openHands.post<Organization>(
      `/api/organizations/${orgId}/switch`,
    );
    return data;
  },

  acceptInvitation: async ({ token }: { token: string }) => {
    const { data } = await openHands.post<{
      success: boolean;
      org_id: string;
      org_name: string;
      role: string;
    }>("/api/organizations/members/invite/accept", { token });

    return data;
  },

  getOrganizationSettings: async ({ orgId }: { orgId: string }) => {
    const { data } = await openHands.get<OrganizationSettingsResponse>(
      `/api/organizations/${orgId}/settings`,
    );
    return data;
  },

  saveOrganizationSettings: async ({
    orgId,
    settings,
  }: {
    orgId: string;
    settings: Partial<Settings> & Record<string, unknown>;
  }) => {
    const { data } = await openHands.patch<OrganizationSettingsResponse>(
      `/api/organizations/${orgId}/settings`,
      settings,
    );
    return data;
  },

  getGitClaims: async ({ orgId }: { orgId: string }) => {
    const { data } = await openHands.get<GitOrgClaim[]>(
      `/api/organizations/${orgId}/git-claims`,
    );
    return data;
  },

  claimGitOrg: async ({
    orgId,
    provider,
    gitOrganization,
  }: {
    orgId: string;
    provider: string;
    gitOrganization: string;
  }) => {
    const { data } = await openHands.post<GitOrgClaim>(
      `/api/organizations/${orgId}/git-claims`,
      { provider, git_organization: gitOrganization },
    );
    return data;
  },

  disconnectGitOrg: async ({
    orgId,
    claimId,
  }: {
    orgId: string;
    claimId: string;
  }) => {
    await openHands.delete(`/api/organizations/${orgId}/git-claims/${claimId}`);
  },

  getOrganizationAppSettings: async () => {
    const { data } = await openHands.get<OrganizationAppSettingsResponse>(
      "/api/organizations/app",
    );
    return data;
  },

  saveOrganizationAppSettings: async (
    settings: OrganizationAppSettingsUpdate,
  ) => {
    const { data } = await openHands.post<OrganizationAppSettingsResponse>(
      "/api/organizations/app",
      settings,
    );
    return data;
  },

  getConversationStats: async ({ orgId }: { orgId: string }) => {
    const { data } = await openHands.get<OrgConversationStats>(
      `/api/organizations/${orgId}/conversations/stats`,
    );
    return data;
  },

  getUsageStats: async ({
    orgId,
    days,
    timeWindow,
  }: {
    orgId: string;
    days?: number;
    timeWindow?: string;
  }) => {
    let resolvedDays: number | undefined;
    if (typeof days === "number") {
      resolvedDays = days;
    } else if (!timeWindow) {
      resolvedDays = 7;
    }
    const params: Record<string, number | string> = {};
    if (typeof resolvedDays === "number") {
      params.days = resolvedDays;
    }
    if (timeWindow) {
      params.time_window = timeWindow;
    }
    const { data } = await openHands.get<OrgUsageStats>(
      `/api/organizations/${orgId}/conversations/usage-stats`,
      { params },
    );
    return data;
  },

  getUserUsageStats: async ({
    orgId,
    limit,
    offset,
    timeWindow,
  }: {
    orgId: string;
    limit?: number;
    offset?: number;
    /** Limits the conversation count; spend columns keep their own periods. */
    timeWindow?: string;
  }) => {
    const params: Record<string, number | string> = {};
    if (typeof limit === "number") {
      params.limit = limit;
    }
    if (typeof offset === "number") {
      params.offset = offset;
    }
    if (timeWindow) {
      params.time_window = timeWindow;
    }
    const { data } = await openHands.get<OrgUserUsageStats>(
      `/api/organizations/${orgId}/conversations/user-usage`,
      { params },
    );
    return data;
  },

  getBudgetSettings: async ({
    orgId,
    usersPage,
    usersPerPage,
    usersSearch,
    usersStatus,
  }: {
    orgId: string;
    usersPage?: number;
    usersPerPage?: number;
    usersSearch?: string;
    usersStatus?: string;
  }) => {
    const params: Record<string, number | string> = {};
    if (typeof usersPage === "number") {
      params.users_page = usersPage;
    }
    if (typeof usersPerPage === "number") {
      params.users_per_page = usersPerPage;
    }
    if (usersSearch) {
      params.users_search = usersSearch;
    }
    if (usersStatus) {
      params.users_status = usersStatus;
    }
    const { data } = await openHands.get<OrgBudgetSettings>(
      `/api/organizations/${orgId}/budgets`,
      { params },
    );
    return data;
  },

  getMyBudget: async ({
    orgId,
    includeSpend = true,
  }: {
    orgId: string;
    includeSpend?: boolean;
  }) => {
    const { data } = await openHands.get<OrgMyBudget>(
      `/api/organizations/${orgId}/budgets/me`,
      { params: { include_spend: includeSpend } },
    );
    return data;
  },

  getMyUsage: async ({
    orgId,
    timeWindow,
  }: {
    orgId: string;
    timeWindow: string;
  }) => {
    const { data } = await openHands.get<OrgMyUsageStats>(
      `/api/organizations/${orgId}/conversations/my-usage`,
      { params: { time_window: timeWindow } },
    );
    return data;
  },

  updateBudgetSettings: async ({
    orgId,
    payload,
  }: {
    orgId: string;
    payload: OrgBudgetSettingsUpdate;
  }) => {
    const { data } = await openHands.patch<OrgBudgetSettings>(
      `/api/organizations/${orgId}/budgets`,
      payload,
    );
    return data;
  },

  upsertBudgetOverride: async ({
    orgId,
    userId,
    payload,
  }: {
    orgId: string;
    userId: string;
    payload: OrgBudgetUserOverrideUpdate;
  }) => {
    const { data } = await openHands.put<OrgBudgetUser>(
      `/api/organizations/${orgId}/budgets/overrides/${userId}`,
      payload,
    );
    return data;
  },

  deleteBudgetOverride: async ({
    orgId,
    userId,
  }: {
    orgId: string;
    userId: string;
  }) => {
    await openHands.delete(
      `/api/organizations/${orgId}/budgets/overrides/${userId}`,
    );
  },

  getConversations: async ({
    orgId,
    page = 1,
    perPage = 20,
    search,
    sortBy = "updated_at",
    sortOrder = "desc",
    executionStatus,
    sandboxStatus,
    timeWindow,
    includeSubConversations = false,
  }: {
    orgId: string;
    page?: number;
    perPage?: number;
    search?: string;
    sortBy?: string;
    sortOrder?: string;
    executionStatus?: string;
    sandboxStatus?: string;
    timeWindow?: string;
    includeSubConversations?: boolean;
  }) => {
    const params = new URLSearchParams();
    params.set("page", String(page));
    params.set("per_page", String(perPage));
    params.set("sort_by", sortBy);
    params.set("sort_order", sortOrder);
    if (search) params.set("search", search);
    if (executionStatus) params.set("execution_status", executionStatus);
    if (sandboxStatus) params.set("sandbox_status", sandboxStatus);
    if (timeWindow) params.set("time_window", timeWindow);
    if (includeSubConversations)
      params.set("include_sub_conversations", "true");

    const { data } = await openHands.get<OrgConversationPage>(
      `/api/organizations/${orgId}/conversations?${params.toString()}`,
    );
    return data;
  },

  getConversation: async ({
    orgId,
    conversationId,
  }: {
    orgId: string;
    conversationId: string;
  }) => {
    const { data } = await openHands.get<OrgConversationResponse>(
      `/api/organizations/${orgId}/conversations/${conversationId}`,
    );
    return data;
  },

  stopConversation: async ({
    orgId,
    conversationId,
  }: {
    orgId: string;
    conversationId: string;
  }) => {
    const { data } = await openHands.post<{
      success: boolean;
      message: string;
      conversation_id: string;
      sandbox_id?: string;
    }>(`/api/organizations/${orgId}/conversations/${conversationId}/stop`);
    return data;
  },

  exportConversationsUrl: ({
    orgId,
    search,
    sortBy = "updated_at",
    sortOrder = "desc",
    executionStatus,
    sandboxStatus,
    timeWindow,
  }: {
    orgId: string;
    search?: string;
    sortBy?: string;
    sortOrder?: string;
    executionStatus?: string;
    sandboxStatus?: string;
    timeWindow?: string;
  }) => {
    const params = new URLSearchParams();
    params.set("sort_by", sortBy);
    params.set("sort_order", sortOrder);
    if (search) params.set("search", search);
    if (executionStatus) params.set("execution_status", executionStatus);

    if (sandboxStatus) params.set("sandbox_status", sandboxStatus);
    if (timeWindow) params.set("time_window", timeWindow);
    return `/api/organizations/${orgId}/conversations/export?${params.toString()}`;
  },

  // Org-shared secrets are usable by all org members but can only be
  // created/edited/deleted by admins/owners (MANAGE_ORG_SECRETS). The
  // value is write-once and never read back by anyone.
  getOrgSecrets: async (orgId: string) => {
    const { data } = await openHands.get<CustomSecretPage>(
      `/api/organizations/${orgId}/secrets`,
    );
    return data;
  },

  createOrgSecret: async (
    orgId: string,
    payload: {
      name: string;
      value: string;
      description?: string;
    } & Partial<SecretDeliverySettings>,
  ) => {
    const { status } = await openHands.post(
      `/api/organizations/${orgId}/secrets`,
      payload,
    );
    return status === 201;
  },

  updateOrgSecret: async (
    orgId: string,
    secretName: string,
    payload: { name?: string; description?: string },
  ) => {
    const { status } = await openHands.put(
      `/api/organizations/${orgId}/secrets/${encodeURIComponent(secretName)}`,
      payload,
    );
    return status === 200;
  },

  // updateOrgSecret never changes how the secret reaches sandboxes.
  updateOrgSecretDelivery: async (
    orgId: string,
    secretName: string,
    delivery: SecretDeliverySettings,
  ) => {
    await openHands.put(
      `/api/organizations/${orgId}/secrets/${encodeURIComponent(secretName)}/delivery`,
      delivery,
    );
  },

  // updateOrgSecret never changes the value. A replacement is conditional on
  // the version read just before it, so a concurrent one is rejected (409).
  // With proxyHosts the secret is delivered through the secret proxy to those
  // hosts from the same write on: the only way to add an approved host.
  replaceOrgSecretValue: async (
    orgId: string,
    secretName: string,
    value: string,
    proxyHosts?: string[],
  ) => {
    const url = `/api/organizations/${orgId}/secrets/${encodeURIComponent(secretName)}`;
    const { data } = await openHands.get<{ version: string }>(`${url}/version`);
    await openHands.put(`${url}/value`, {
      value,
      expected_version: data.version,
      request_id: randomUUID(),
      proxy_hosts: proxyHosts,
    });
  },

  deleteOrgSecret: async (orgId: string, secretName: string) => {
    const { status } = await openHands.delete(
      `/api/organizations/${orgId}/secrets/${encodeURIComponent(secretName)}`,
    );
    return status === 200;
  },

  // Every member reads them (credentials masked) and launches with them;
  // only admins/owners (MANAGE_ORG_MCP) create, edit or delete them.
  getOrgMcpServers: async (orgId: string) => {
    const { data } = await openHands.get<OrgMcpServerPage>(
      `/api/organizations/${orgId}/mcp-servers`,
    );
    return data;
  },

  createOrgMcpServer: async (orgId: string, payload: OrgMcpServerCreate) => {
    const { status } = await openHands.post(
      `/api/organizations/${orgId}/mcp-servers`,
      payload,
    );
    return status === 201;
  },

  updateOrgMcpServer: async (
    orgId: string,
    name: string,
    payload: OrgMcpServerUpdate,
  ) => {
    const { status } = await openHands.put(
      `/api/organizations/${orgId}/mcp-servers/${encodeURIComponent(name)}`,
      payload,
    );
    return status === 200;
  },

  deleteOrgMcpServer: async (orgId: string, name: string) => {
    const { status } = await openHands.delete(
      `/api/organizations/${orgId}/mcp-servers/${encodeURIComponent(name)}`,
    );
    return status === 200;
  },

  // A member's own OAuth tokens for a user-managed listing, taken server-side
  // from the finished OAuth job.
  connectOrgMcpServer: async (orgId: string, name: string, jobId: string) => {
    const { status } = await openHands.put(
      `/api/organizations/${orgId}/mcp-servers/${encodeURIComponent(name)}/connection`,
      { job_id: jobId },
    );
    return status === 200;
  },

  disconnectOrgMcpServer: async (orgId: string, name: string) => {
    const { status } = await openHands.delete(
      `/api/organizations/${orgId}/mcp-servers/${encodeURIComponent(name)}/connection`,
    );
    return status === 200;
  },
};

interface OrgConversationStats {
  active_conversations: number;
  running_runtimes: number;
  completed_24h: number;
  completed_7d: number;
  completed_30d: number;
  total_cost: number;
  total_prompt_tokens: number;
  total_completion_tokens: number;
  total_tokens: number;
}

interface DailyUsageData {
  date: string;
  tokens: number;
  conversations: number;
}

interface TeamUsageData {
  user_id: string;
  user_email: string | null;
  user_name: string | null;
  conversation_count: number;
  total_tokens: number;
  percentage: number;
}

interface OrgUserUsageRow {
  user_id: string;
  user_email: string | null;
  user_name: string | null;
  account_type?: "human" | "service";
  conversation_count: number;
  first_conversation_at: string | null;
  last_conversation_at: string | null;
  first_login_at: string | null;
  last_login_at: string | null;
  spend_mtd: number;
  spend_ytd: number;
  spend_lifetime: number;
  budget_monthly_limit: number | null;
  budget_is_disabled: boolean;
  prs_merged: number | null;
}

interface OrgUserUsageStats {
  items: OrgUserUsageRow[];
  has_more: boolean;
}

interface ModelUsageData {
  model_name: string;
  conversation_count: number;
  total_tokens: number;
  total_cost: number;
}

interface AgentUsageData {
  agent_name: string;
  conversation_count: number;
  total_cost: number;
}

interface OrgUsageStats {
  active_users: number;
  agent_runs: number;
  usage_conversation_count: number;
  total_tokens: number;
  estimated_spend: number;
  daily_usage: DailyUsageData[];
  team_usage: TeamUsageData[];
  model_usage: ModelUsageData[];
  agent_usage: AgentUsageData[];
}

export interface OrgMyUsageStats {
  total_spend: number;
  previous_period_spend: number;
  daily_spend: { date: string; cost: number }[];
  model_usage: ModelUsageData[];
  recent_usage: {
    conversation_id: string;
    title: string | null;
    updated_at: string | null;
    accumulated_cost: number;
  }[];
}

export interface OrgMyBudget {
  enabled: boolean;
  monthly_limit?: number | null;
  is_disabled?: boolean;
  is_override?: boolean;
  limit_updated_at?: string | null;
  current_spend?: number | null;
  cycle_start_at?: string | null;
  cycle_end_at?: string | null;
  spend_status?: "live" | "stale" | "unavailable" | null;
  spend_observed_at?: string | null;
  org_monthly_limit?: number | null;
  org_current_spend?: number | null;
}

interface OrgBudgetThreshold {
  id: number;
  percentage: number;
  email_enabled: boolean;
  slack_enabled: boolean;
}

interface OrgBudgetUser {
  user_id: string;
  user_email: string | null;
  user_name: string | null;
  current_spend: number | null;
  monthly_limit: number | null;
  effective_monthly_limit: number | null;
  is_disabled: boolean;
  is_override: boolean;
  reconciliation_state?:
    "inactive" | "pending" | "healthy" | "degraded" | "failed" | null;
  reconciliation_error?: string | null;
  applied_at?: string | null;
}

interface OrgBudgetSettings {
  enabled: boolean;
  monthly_limit: number | null;
  email_alerts_available: boolean;
  slack_integration_configured: boolean;
  slack_workspace_connected: boolean;
  litellm_last_sync_at: string | null;
  litellm_last_sync_status: string | null;
  litellm_last_sync_error: string | null;
  reconciliation_state:
    "inactive" | "pending" | "healthy" | "degraded" | "failed";
  reconciliation_error: string | null;
  desired_team_max_budget: number | null;
  applied_team_max_budget: number | null;
  budget_policy_matches: boolean | null;
  applied_at: string | null;
  applied_policy_observed_at: string | null;
  reset_day: number;
  slack_channel: string | null;
  slack_team_id: string | null;
  limit_reached_instructions?: string | null;
  default_user_monthly_limit: number | null;
  cycle_start_at: string;
  cycle_end_at: string;
  spend_status: "live" | "stale" | "unavailable";
  spend_observed_at: string | null;
  current_spend: number | null;
  current_spend_percentage: number | null;
  unmapped_spend: number | null;
  unmapped_member_count: number | null;
  thresholds: OrgBudgetThreshold[];
  users: OrgBudgetUser[];
  users_total: number;
  users_page: number;
  users_per_page: number;
}

interface OrgBudgetSettingsUpdate {
  enabled?: boolean | null;
  monthly_limit?: number | null;
  reset_day?: number | null;
  default_user_monthly_limit?: number | null;
  slack_channel?: string | null;
  slack_team_id?: string | null;
  limit_reached_instructions?: string | null;
  thresholds?:
    | {
        percentage: number;
        email_enabled: boolean;
        slack_enabled: boolean;
      }[]
    | null;
}

interface OrgBudgetUserOverrideUpdate {
  monthly_limit?: number | null;
  is_disabled: boolean;
}

interface OrgConversationResponse {
  id: string;
  title: string;
  llm_model: string | null;
  agent_kind: string;
  user_id: string;
  user_email: string | null;
  created_at: string;
  updated_at: string;
  sandbox_id: string | null;
  sandbox_status: string | null;
  runtime_url: string | null;
  execution_status: string | null;
  selected_repository: string | null;
  selected_branch: string | null;
  git_provider: Provider | null;
  trigger: string | null;
  pr_number: number[];
  pr_merged: boolean | null;
  tags: Record<string, string>;
  accumulated_cost: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  cache_read_tokens: number;
  cache_write_tokens: number;
}

interface OrgConversationPage {
  items: OrgConversationResponse[];
  total_items: number;
  page: number;
  per_page: number;
  total_pages: number;
}
