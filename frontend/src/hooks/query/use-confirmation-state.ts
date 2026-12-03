import { useQuery } from "@tanstack/react-query";
import EventService from "#/api/event-service/event-service.api";

/**
 * The App Server's view of a conversation's confirmation state. Keyed by the
 * awaiting event so every new confirmation reads a fresh snapshot.
 */
export const useConfirmationState = (
  conversationId: string | null | undefined,
  awaitingEventId: string | null | undefined,
  enabled: boolean,
) =>
  useQuery({
    queryKey: ["confirmation-state", conversationId, awaitingEventId],
    queryFn: () => {
      if (!conversationId) throw new Error("Conversation ID is required");
      return EventService.getConfirmationState(conversationId);
    },
    enabled: enabled && !!conversationId && !!awaitingEventId,
    staleTime: 0,
    gcTime: 0,
    retry: false,
  });
