import { useQuery } from "@tanstack/react-query";
import { useConversationId } from "#/hooks/use-conversation-id";
import { I18nKey } from "#/i18n/declaration";
import { useRuntimeIsReady } from "#/hooks/use-runtime-is-ready";
import V1ConversationService from "#/api/conversation-service/v1-conversation-service.api";
import { transformVSCodeUrl, withEditorToken } from "#/utils/vscode-url-helper";
import { useBatchAppConversations } from "./use-batch-app-conversations";
import { useBatchSandboxes } from "./use-batch-sandboxes";

interface VSCodeUrlResult {
  url: string | null;
  error: I18nKey | null;
}

/**
 * Unified hook to get VSCode URL for both legacy (V0) and V1 conversations
 * - V0: Uses the legacy getVSCodeUrl API endpoint
 * - V1: Takes the VSCode URL from sandbox exposed_urls and asks the agent
 *   server for the editor token, which is not the session API key.
 */
export const useUnifiedVSCodeUrl = () => {
  const { conversationId } = useConversationId();
  const runtimeIsReady = useRuntimeIsReady({ allowAgentError: true });

  // Don't fetch for task IDs (format: "task-{uuid}"); the real conversation ID is
  // resolved by useTaskPolling. Mirrors useActiveConversation.
  const isTaskId = conversationId.startsWith("task-");

  const appConversationsQuery = useBatchAppConversations(
    isTaskId ? [] : [conversationId],
  );
  const appConversation = appConversationsQuery.data?.[0];
  const sandboxId = appConversation?.sandbox_id;

  const sandboxesQuery = useBatchSandboxes(sandboxId ? [sandboxId] : []);
  const sandbox = sandboxesQuery?.data?.[0];

  const mainQuery = useQuery<VSCodeUrlResult>({
    queryKey: ["unified", "vscode_url", conversationId, sandbox],
    queryFn: async () => {
      if (!conversationId) throw new Error("No conversation ID");

      if (!sandbox) {
        return {
          url: null,
          error: I18nKey.VSCODE$URL_NOT_AVAILABLE,
        };
      }

      const vscodeUrl = sandbox.exposed_urls?.find(
        (url) => url.name === "VSCODE",
      );

      if (!vscodeUrl) {
        return {
          url: null,
          error: I18nKey.VSCODE$URL_NOT_AVAILABLE,
        };
      }

      const agentServer = sandbox.exposed_urls?.find(
        (url) => url.name === "AGENT_SERVER",
      );

      if (!agentServer || !sandbox.session_api_key) {
        return {
          url: null,
          error: I18nKey.VSCODE$URL_NOT_AVAILABLE,
        };
      }

      // The URL is only parsed for its path prefix and host.
      const { vscode_url: agentServerVSCodeUrl } =
        await V1ConversationService.getVSCodeUrl(
          conversationId,
          `${agentServer.url.replace(/\/$/, "")}/api/conversations/${conversationId}`,
          sandbox.session_api_key,
        );

      const editorUrl = agentServerVSCodeUrl
        ? withEditorToken(vscodeUrl.url, agentServerVSCodeUrl)
        : null;

      if (!editorUrl) {
        return {
          url: null,
          error: I18nKey.VSCODE$URL_NOT_AVAILABLE,
        };
      }

      return {
        url: transformVSCodeUrl(editorUrl),
        error: null,
      };
    },
    enabled: runtimeIsReady && !!conversationId && !!sandboxesQuery.data,
    refetchOnMount: true,
    retry: 3,
  });

  const isLoading =
    appConversationsQuery.isLoading ||
    sandboxesQuery.isLoading ||
    mainQuery.isLoading;

  // Explicitly destructure to avoid excessive re-renders from spreading the entire query object
  return {
    data: mainQuery.data,
    error: mainQuery.error,
    isLoading,
    isError: mainQuery.isError,
    isSuccess: mainQuery.isSuccess,
    status: mainQuery.status,
    refetch: mainQuery.refetch,
  };
};
