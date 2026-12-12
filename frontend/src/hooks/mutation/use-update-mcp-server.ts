import { useMutation, useQueryClient } from "@tanstack/react-query";
import { isAxiosError } from "axios";
import i18next from "i18next";
import AgentProfilesService, {
  AgentProfileSaveInput,
} from "#/api/agent-profiles-service/agent-profiles-service.api";
import SettingsService from "#/api/settings-service/settings-service.api";
import {
  MCPAuthCredential,
  MCPSHTTPServer,
  MCPConfig,
  MCPSSEServer,
  MCPStdioServer,
} from "#/types/settings";
import { parseMcpConfig, toSdkMcpConfig } from "#/utils/mcp-config";
import { useSelectedOrganizationId } from "#/context/use-selected-organization";
import { SETTINGS_QUERY_KEYS } from "#/hooks/query/query-keys";
import { AGENT_PROFILES_QUERY_KEY } from "#/hooks/query/use-agent-profiles";
import { I18nKey } from "#/i18n/declaration";
import { displayErrorToast } from "#/utils/custom-toast-handlers";

type MCPServerType = "sse" | "stdio" | "shttp";

interface MCPServerConfig {
  type: MCPServerType;
  name?: string;
  url?: string;
  api_key?: string;
  auth?: MCPAuthCredential;
  timeout?: number;
  command?: string;
  args?: string[];
  env?: Record<string, string>;
}

/**
 * Whether an edit removes the stored credential: the form chose "None", or
 * sent no key for a server that had one.
 */
export function remoteCredentialRemoved(
  previous: MCPSSEServer | MCPSHTTPServer | undefined,
  server: MCPServerConfig,
): boolean {
  if (server.auth) return server.auth.strategy === "none";
  return previous?.api_key !== undefined && !server.api_key;
}

function withoutAuthorizationHeader(
  headers: Record<string, string>,
): Record<string, string> {
  return Object.fromEntries(
    Object.entries(headers).filter(
      ([key]) => key.toLowerCase() !== "authorization",
    ),
  );
}

export function withExplicitMcpAuthClear(
  serialized: NonNullable<ReturnType<typeof toSdkMcpConfig>>,
  server: MCPSSEServer | MCPSHTTPServer,
) {
  if (!server.name || !serialized[server.name]) {
    return serialized;
  }
  const headers = withoutAuthorizationHeader(server.headers ?? {});
  return {
    ...serialized,
    [server.name]: {
      ...serialized[server.name],
      auth: null,
      ...(server.headers && { headers }),
    },
  };
}

export function updatedRemoteServer(
  current: string | MCPSSEServer | MCPSHTTPServer,
  server: MCPServerConfig,
): MCPSSEServer | MCPSHTTPServer {
  const updated: MCPSHTTPServer = {
    ...(typeof current === "object" ? current : {}),
    url: server.url!,
  };
  // Renaming changes the config key; the backend matches the entry to its
  // stored credentials by URL, so they survive the rename.
  if (server.name) {
    updated.name = server.name;
  }
  if (server.type === "shttp" && server.timeout !== undefined) {
    updated.timeout = server.timeout;
  } else {
    delete updated.timeout;
  }
  if (server.api_key) {
    updated.api_key = server.api_key;
    // The form edits header authentication as its own method, so a key sent
    // for such a server replaces the credential instead of rewriting its
    // Authorization header.
    if (updated.auth?.strategy === "header") delete updated.auth;
  } else {
    delete updated.api_key;
  }
  if (server.auth) {
    updated.auth = server.auth;
    // It also replaces a key stored as a top-level Authorization header.
    if (updated.headers) {
      updated.headers = withoutAuthorizationHeader(updated.headers);
    }
  }
  return updated;
}

/**
 * Point the member's personal agent profiles that select MCP server
 * ``oldName`` at ``newName``; a profile that keeps the old name fails to
 * launch. Best effort: the rename is already saved, so a failure is
 * reported instead of thrown.
 */
export async function repointAgentProfileMcpRefs(
  oldName: string,
  newName: string,
): Promise<void> {
  try {
    const { profiles } = await AgentProfilesService.listProfiles();
    const affected = profiles.filter(
      (p) => p.scope === "personal" && p.mcp_server_refs?.includes(oldName),
    );
    for (const summary of affected) {
      // Sequential: each save overwrites the whole profile from a fresh read.
      // eslint-disable-next-line no-await-in-loop
      const { profile } = await AgentProfilesService.getProfile(
        summary.name,
        "personal",
      );
      const { id, name, revision, ...rest } = profile;
      const refs = (profile.mcp_server_refs ?? []).map((ref) =>
        ref === oldName ? newName : ref,
      );
      // eslint-disable-next-line no-await-in-loop
      await AgentProfilesService.saveProfile(
        summary.name,
        { ...rest, mcp_server_refs: refs } as AgentProfileSaveInput,
        "personal",
      );
    }
  } catch (error) {
    // No agent profiles API on this backend: nothing to update.
    if (isAxiosError(error) && error.response?.status === 404) return;
    displayErrorToast(
      i18next.t(I18nKey.SETTINGS$MCP_RENAME_PROFILES_NOT_UPDATED, {
        name: oldName,
      }),
    );
  }
}

export function useUpdateMcpServer() {
  const queryClient = useQueryClient();
  const { organizationId } = useSelectedOrganizationId();

  return useMutation({
    mutationFn: async ({
      serverId,
      server,
    }: {
      serverId: string;
      server: MCPServerConfig;
    }): Promise<void> => {
      // Fetch fresh settings at mutation time to avoid stale closure issues
      const settings = await SettingsService.getSettings();

      const currentConfig = parseMcpConfig(
        settings?.agent_settings?.mcp_config,
      );

      const newConfig: MCPConfig = {
        sse_servers: [...currentConfig.sse_servers],
        stdio_servers: [...currentConfig.stdio_servers],
        shttp_servers: [...currentConfig.shttp_servers],
      };
      const [serverType, indexStr] = serverId.split("-");
      const index = parseInt(indexStr, 10);
      let previousRemote: MCPSSEServer | MCPSHTTPServer | undefined;
      let updatedRemote: MCPSSEServer | MCPSHTTPServer | undefined;
      let previousName: string | undefined;

      if (serverType === "sse") {
        const current = newConfig.sse_servers[index];
        previousRemote = typeof current === "object" ? current : undefined;
        previousName = previousRemote?.name;
        updatedRemote = updatedRemoteServer(current, server);
        newConfig.sse_servers[index] = updatedRemote;
      } else if (serverType === "stdio") {
        const current = newConfig.stdio_servers[index];
        previousName = current?.name;
        const stdioServer: MCPStdioServer = {
          // The off switch and the settings the form has no field for.
          ...(current?.enabled !== undefined && { enabled: current.enabled }),
          ...(current?.passthrough && { passthrough: current.passthrough }),
          name: server.name!,
          command: server.command!,
          ...(server.args && { args: server.args }),
          env: server.env ?? {},
        };
        newConfig.stdio_servers[index] = stdioServer;
      } else if (serverType === "shttp") {
        const current = newConfig.shttp_servers[index];
        previousRemote = typeof current === "object" ? current : undefined;
        previousName = previousRemote?.name;
        updatedRemote = updatedRemoteServer(current, server);
        newConfig.shttp_servers[index] = updatedRemote;
      }

      let serialized = toSdkMcpConfig(newConfig);
      if (
        remoteCredentialRemoved(previousRemote, server) &&
        serialized &&
        updatedRemote
      ) {
        serialized = withExplicitMcpAuthClear(serialized, updatedRemote);
      }
      const payload = {
        agent_settings_diff: { mcp_config: serialized },
      };

      await SettingsService.saveSettings(payload);

      if (previousName && server.name && server.name !== previousName) {
        await repointAgentProfileMcpRefs(previousName, server.name);
      }
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: SETTINGS_QUERY_KEYS.personal(organizationId),
      });
      queryClient.invalidateQueries({ queryKey: [AGENT_PROFILES_QUERY_KEY] });
    },
  });
}
