import type { ExternalAgentClientId } from "#/api/organization-service/external-agents.api";

export const EXTERNAL_AGENT_CLIENTS: {
  id: ExternalAgentClientId;
  name: string;
}[] = [
  { id: "claude-code", name: "Claude Code" },
  { id: "codex", name: "Codex" },
  { id: "chatgpt", name: "ChatGPT" },
];

export const externalAgentClientName = (id: ExternalAgentClientId) =>
  EXTERNAL_AGENT_CLIENTS.find((client) => client.id === id)?.name ?? id;

/**
 * The command that adds the endpoint to a CLI client. ChatGPT has none: it uses a connector form.
 * The endpoint has no dynamic client registration, so each command names its built-in client id.
 */
export const externalAgentSetupCommand = (
  id: ExternalAgentClientId,
  mcpUrl: string,
): string | null => {
  if (id === "claude-code") {
    return `claude mcp add --transport http --client-id claude-code openhands ${mcpUrl}`;
  }
  if (id === "codex") {
    return `codex mcp add openhands --url ${mcpUrl} --oauth-client-id codex`;
  }
  return null;
};
