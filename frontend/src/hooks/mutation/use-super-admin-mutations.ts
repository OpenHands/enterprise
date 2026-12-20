import { useMutation, useQueryClient } from "@tanstack/react-query";
import axios from "axios";
import { useTranslation } from "react-i18next";
import {
  superAdminService,
  type InstanceSettings,
  type SetupStateUpdate,
  type SuperAdminGroupAction,
} from "#/api/super-admin-service/super-admin-service.api";
import { I18nKey } from "#/i18n/declaration";
import {
  displayErrorToast,
  displaySuccessToast,
} from "#/utils/custom-toast-handlers";
import { retrieveAxiosErrorMessage } from "#/utils/retrieve-axios-error-message";
import { SUPER_ADMIN_QUERY_KEYS } from "#/hooks/query/use-super-admin";
import { LICENSE_QUERY_KEYS } from "#/hooks/query/use-license-status";
import { ORG_SANDBOX_ACCESS_QUERY_KEY } from "#/hooks/query/use-org-sandbox-access";
import { QUERY_KEYS } from "#/hooks/query/query-keys";
import { adminService } from "#/api/admin-service/admin-service.api";
import type {
  WebClientConfig,
  WebClientFeatureFlags,
} from "#/api/option-service/option.types";

export const useGrantSuperAdmin = () => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();

  return useMutation({
    mutationFn: (params: { email: string } | { userId: string }) =>
      superAdminService.grantSuperAdmin(params),
    onSuccess: () => {
      displaySuccessToast(t(I18nKey.SUPER_ADMIN$GRANT_ADMIN_SUCCESS));
      queryClient.invalidateQueries({
        queryKey: SUPER_ADMIN_QUERY_KEYS.admins,
      });
      queryClient.invalidateQueries({ queryKey: SUPER_ADMIN_QUERY_KEYS.users });
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) ||
          t(I18nKey.SUPER_ADMIN$GRANT_ADMIN_ERROR),
      );
    },
  });
};

export const useRevokeSuperAdmin = () => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();

  return useMutation({
    mutationFn: ({ userId }: { userId: string }) =>
      superAdminService.revokeSuperAdmin({ userId }),
    onSuccess: () => {
      displaySuccessToast(t(I18nKey.SUPER_ADMIN$REVOKE_SUCCESS));
      queryClient.invalidateQueries({
        queryKey: SUPER_ADMIN_QUERY_KEYS.admins,
      });
      queryClient.invalidateQueries({ queryKey: SUPER_ADMIN_QUERY_KEYS.users });
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) || t(I18nKey.SUPER_ADMIN$REVOKE_ERROR),
      );
    },
  });
};

export const useResetSuperAdminSandboxAccess = () => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();

  return useMutation({
    mutationFn: superAdminService.resetSandboxAccess,
    onSuccess: (_, orgId) => {
      displaySuccessToast(t(I18nKey.SUPER_ADMIN$RESET_SANDBOX_ACCESS_SUCCESS));
      void queryClient.invalidateQueries({
        queryKey: SUPER_ADMIN_QUERY_KEYS.organizations,
      });
      void queryClient.invalidateQueries({
        queryKey: [ORG_SANDBOX_ACCESS_QUERY_KEY, orgId],
      });
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) ||
          t(I18nKey.SUPER_ADMIN$RESET_SANDBOX_ACCESS_ERROR),
      );
    },
  });
};

export const useDeleteSuperAdminOrganization = () => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();

  return useMutation({
    mutationFn: ({ orgId }: { orgId: string }) =>
      superAdminService.deleteOrganization({ orgId }),
    onSuccess: () => {
      displaySuccessToast(t(I18nKey.ORG$DELETE_ORGANIZATION_SUCCESS));
      queryClient.invalidateQueries({
        queryKey: SUPER_ADMIN_QUERY_KEYS.organizations,
      });
      queryClient.invalidateQueries({ queryKey: ["organizations"] });
      queryClient.invalidateQueries({ queryKey: SUPER_ADMIN_QUERY_KEYS.users });
      queryClient.invalidateQueries({ queryKey: LICENSE_QUERY_KEYS.usage });
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) ||
          t(I18nKey.ORG$DELETE_ORGANIZATION_ERROR),
      );
    },
  });
};

export const useUpdateSuperAdminUserStatus = () => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();

  return useMutation({
    mutationFn: ({
      userId,
      status,
    }: {
      userId: string;
      status: "active" | "inactive";
    }) => superAdminService.updateUserStatus({ userId, status }),
    onSuccess: (_data, variables) => {
      displaySuccessToast(
        variables.status === "inactive"
          ? t(I18nKey.SUPER_ADMIN$USER_SUSPEND_SUCCESS)
          : t(I18nKey.SUPER_ADMIN$USER_RESUME_SUCCESS),
      );
      queryClient.invalidateQueries({ queryKey: SUPER_ADMIN_QUERY_KEYS.users });
      queryClient.invalidateQueries({ queryKey: LICENSE_QUERY_KEYS.usage });
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) ||
          t(I18nKey.SUPER_ADMIN$USER_STATUS_ERROR),
      );
    },
  });
};

export const useRemoveSuperAdminUser = () => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();

  return useMutation({
    mutationFn: ({ userId }: { userId: string }) =>
      superAdminService.removeUser({ userId }),
    onSuccess: () => {
      displaySuccessToast(t(I18nKey.SUPER_ADMIN$USER_REMOVE_SUCCESS));
      queryClient.invalidateQueries({ queryKey: SUPER_ADMIN_QUERY_KEYS.users });
      queryClient.invalidateQueries({ queryKey: LICENSE_QUERY_KEYS.usage });
      queryClient.invalidateQueries({
        queryKey: SUPER_ADMIN_QUERY_KEYS.organizations,
      });
      queryClient.invalidateQueries({
        queryKey: SUPER_ADMIN_QUERY_KEYS.admins,
      });
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) ||
          t(I18nKey.SUPER_ADMIN$USER_REMOVE_ERROR),
      );
    },
  });
};

export const useUpdateSuperAdminUserGroups = () => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();

  return useMutation({
    mutationFn: ({
      userId,
      action,
      orgIds,
      role,
    }: {
      userId: string;
      action: SuperAdminGroupAction;
      orgIds: string[];
      role?: "member" | "admin" | "owner";
    }) => superAdminService.updateUserGroups({ userId, action, orgIds, role }),
    onSuccess: () => {
      displaySuccessToast(t(I18nKey.SUPER_ADMIN$GROUPS_UPDATED));
      queryClient.invalidateQueries({ queryKey: SUPER_ADMIN_QUERY_KEYS.users });
      queryClient.invalidateQueries({
        queryKey: SUPER_ADMIN_QUERY_KEYS.organizations,
      });
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) ||
          t(I18nKey.SUPER_ADMIN$GROUPS_UPDATE_ERROR),
      );
    },
  });
};

export const useUpdateInstanceSettings = () => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();

  return useMutation({
    mutationFn: (settings: Partial<InstanceSettings>) =>
      superAdminService.updateInstanceSettings(settings),
    onSuccess: (data) => {
      queryClient.setQueryData(SUPER_ADMIN_QUERY_KEYS.instanceSettings, data);
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) ||
          t(I18nKey.SUPER_ADMIN$INSTANCE_LOGO_ERROR),
      );
    },
    meta: { disableToast: true },
  });
};

/** Saves the label that starts OpenHands. Super Admins only. */
export const useUpdateResolverLabel = () => {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (resolverLabel: string) =>
      superAdminService.updateResolverLabel(resolverLabel),
    onSuccess: (data) => {
      queryClient.setQueryData(SUPER_ADMIN_QUERY_KEYS.resolverLabel, data);
    },
  });
};

export const useUpdateSetupState = () => {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (update: SetupStateUpdate) =>
      superAdminService.updateSetupState(update),
    onSuccess: (data) => {
      queryClient.setQueryData(SUPER_ADMIN_QUERY_KEYS.setupState, data);
    },
  });
};

export const SERVICE_ACCOUNTS_FLAG_KEY = "ENABLE_SERVICE_ACCOUNTS";

interface InstanceFeatureFlag {
  /** The database flag the switch writes. */
  key: string;
  description: string;
  /** The web-client config flags that follow the database flag. */
  configFlags: (keyof WebClientFeatureFlags)[];
}

/**
 * Turn a feature on or off for the whole instance by writing its database
 * flag. Before the first write the flag only has its env-var default and no
 * row, so a 404 on update creates it.
 */
const useSetInstanceFeatureFlag = ({
  key,
  description,
  configFlags,
}: InstanceFeatureFlag) => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();

  return useMutation({
    mutationFn: async (enabled: boolean) => {
      try {
        return await adminService.updateFeatureFlag(key, { enabled });
      } catch (error) {
        if (axios.isAxiosError(error) && error.response?.status === 404) {
          return adminService.createFeatureFlag({ key, description, enabled });
        }
        throw error;
      }
    },
    // Write the saved value into the config. Do not refetch: each server
    // process caches flags for a few seconds, so a read served by another
    // process could still return the old value.
    onSuccess: (flag) => {
      queryClient.setQueryData<WebClientConfig>(
        QUERY_KEYS.WEB_CLIENT_CONFIG,
        (config) =>
          config && {
            ...config,
            feature_flags: {
              ...config.feature_flags,
              ...Object.fromEntries(
                configFlags.map((configFlag) => [configFlag, flag.enabled]),
              ),
            },
          },
      );
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) || t(I18nKey.ERROR$GENERIC),
      );
    },
    meta: { disableToast: true },
  });
};

/** Writes the ``ENABLE_SERVICE_ACCOUNTS`` database flag. */
export const useSetServiceAccountsEnabled = () =>
  useSetInstanceFeatureFlag({
    key: SERVICE_ACCOUNTS_FLAG_KEY,
    description: "Enable Service Accounts",
    configFlags: ["enable_service_accounts"],
  });

/**
 * Writes the ``ENABLE_AGENT_PROFILES`` database flag, which drives the Agent
 * Profiles page, the Agent Context page and organization agent profiles.
 */
export const useSetAgentProfilesEnabled = () =>
  useSetInstanceFeatureFlag({
    key: "ENABLE_AGENT_PROFILES",
    description: "Enable Agent Profiles",
    configFlags: [
      "enable_agent_profiles_page",
      "enable_agent_context_page",
      "enable_org_agent_profiles",
    ],
  });

/** Writes the ``GITHUB_SCOPE_REPO_SEARCH_TO_INSTALLATIONS`` database flag. */
export const useSetGithubRepoSearchScopedToInstallations = () =>
  useSetInstanceFeatureFlag({
    key: "GITHUB_SCOPE_REPO_SEARCH_TO_INSTALLATIONS",
    description:
      "Limit GitHub repository search to organizations with the App installed",
    configFlags: ["github_scope_repo_search_to_installations"],
  });

/** Writes the ``ENABLE_ORG_MCP_SERVERS`` database flag. */
export const useSetOrgMcpServersEnabled = () =>
  useSetInstanceFeatureFlag({
    key: "ENABLE_ORG_MCP_SERVERS",
    description: "Enable Organization MCP Servers",
    configFlags: ["enable_org_mcp_servers"],
  });

/** Writes the ``ENABLE_FACTORIES`` database flag. */
export const useSetFactoriesEnabled = () =>
  useSetInstanceFeatureFlag({
    key: "ENABLE_FACTORIES",
    description: "Enable Factories",
    configFlags: ["enable_factories"],
  });

/** Writes the ``ENABLE_FACTORY_DASHBOARDS`` database flag. */
export const useSetFactoryDashboardsEnabled = () =>
  useSetInstanceFeatureFlag({
    key: "ENABLE_FACTORY_DASHBOARDS",
    description: "Enable Factory Dashboards",
    configFlags: ["enable_factory_dashboards"],
  });

/** Writes the ``ENABLE_CANVAS_APPS`` database flag. */
export const useSetCanvasAppsEnabled = () =>
  useSetInstanceFeatureFlag({
    key: "ENABLE_CANVAS_APPS",
    description: "Enable Agent Canvas Apps",
    configFlags: ["enable_canvas_apps"],
  });

/**
 * Writes the ``ENABLE_SECRET_PROXY`` database flag's Instance switch. The
 * organizations that may use proxy delivery are that flag's include rules;
 * the switch on its own admits none. Turning it off revokes live grants.
 */
export const useSetSecretProxyEnabled = () =>
  useSetInstanceFeatureFlag({
    key: "ENABLE_SECRET_PROXY",
    description: "Enable Secret Proxy (beta)",
    configFlags: ["enable_secret_proxy"],
  });

/**
 * Writes the ``ENABLE_ORG_SANDBOX_SPECS`` database flag, which shows Org Admins
 * Organization > Sandbox Access (OHE-4441).
 */
export const useSetOrgSandboxSpecsEnabled = () =>
  useSetInstanceFeatureFlag({
    key: "ENABLE_ORG_SANDBOX_SPECS",
    description: "Let Org Admins choose sandbox access",
    configFlags: ["enable_org_sandbox_specs"],
  });

/**
 * Writes the switch of the ``ENABLE_GITLAB_RELAY`` database flag. On its own
 * it enables no organization: the organizations are added one at a time
 * through ``/api/admin/gitlab-relay``. No web-client config flag follows it.
 */
export const useSetGitLabRelayEnabled = () =>
  useSetInstanceFeatureFlag({
    key: "ENABLE_GITLAB_RELAY",
    description: "Enable GitLab HTTPS Relay (beta) for chosen organizations",
    configFlags: [],
  });

/** Writes the ``ENABLE_AUDIT_LOG`` database flag. */
export const useSetAuditLogEnabled = () =>
  useSetInstanceFeatureFlag({
    key: "ENABLE_AUDIT_LOG",
    description: "Show Org Owners and Admins the Audit Log",
    configFlags: ["enable_audit_log"],
  });

/**
 * Writes the ``ENABLE_ALL_HANDS_MODE`` database flag, which shows Org Admins
 * the All Hands Mode switch on Settings > Organization. While it is off the
 * server refuses every follow-up, whatever an organization saved.
 */
export const useSetAllHandsModeEnabled = () =>
  useSetInstanceFeatureFlag({
    key: "ENABLE_ALL_HANDS_MODE",
    description: "Enable All Hands Mode (beta)",
    configFlags: ["enable_all_hands_mode"],
  });
