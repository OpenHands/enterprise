import { useQuery } from "@tanstack/react-query";
import PendingMessageService from "#/api/pending-message-service/pending-message-service.api";

export const unresolvedPendingMessagesQueryKey = (conversationId: string) =>
  ["pending-messages", conversationId] as const;

export function useUnresolvedPendingMessages(
  conversationId: string,
  enabled: boolean,
) {
  return useQuery({
    queryKey: unresolvedPendingMessagesQueryKey(conversationId),
    queryFn: () => PendingMessageService.listUnresolved(conversationId),
    enabled,
    retry: false,
    refetchInterval: (query) => (query.state.error ? false : 30_000),
  });
}
