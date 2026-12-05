import { useMutation, useQueryClient } from "@tanstack/react-query";
import PendingMessageService from "#/api/pending-message-service/pending-message-service.api";
import { unresolvedPendingMessagesQueryKey } from "#/hooks/query/use-unresolved-pending-messages";

export function useRecoverPendingMessage(conversationId: string) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({
      messageId,
      action,
    }: {
      messageId: string;
      action: "retry" | "resolve";
    }) => PendingMessageService[action](conversationId, messageId),
    onSettled: () =>
      queryClient.invalidateQueries({
        queryKey: unresolvedPendingMessagesQueryKey(conversationId),
      }),
  });
}
