import { create } from "zustand";
import {
  getConversationState,
  setConversationState,
} from "#/utils/conversation-local-storage";
import type { MarketplaceLoadWarning } from "#/utils/marketplace-load-error";

/**
 * Marketplace load warnings, per conversation.
 *
 * Separate from the conversation's error banner (``useErrorMessageStore``):
 * a marketplace that failed to load is non-fatal, so later events, errors
 * and reconnects neither replace nor clear these warnings. Each warning is
 * identified by its event id, so a replayed event is not shown twice, and a
 * dismissed one (remembered in the conversation's local storage) stays
 * dismissed when the agent-server replays the conversation's events.
 */
function dismissedWarnings(conversationId: string): string[] {
  return (
    getConversationState(conversationId).dismissedMarketplaceWarnings ?? []
  );
}

interface MarketplaceWarningState {
  warningsByConversation: Record<string, MarketplaceLoadWarning[]>;
  /** Every warning event id each conversation has received. */
  seenEventIdsByConversation: Record<string, string[]>;
  addMarketplaceWarning: (
    conversationId: string,
    warning: MarketplaceLoadWarning,
  ) => void;
  dismissMarketplaceWarning: (conversationId: string, eventId: string) => void;
}

export const useMarketplaceWarningStore = create<MarketplaceWarningState>(
  (set) => ({
    warningsByConversation: {},
    seenEventIdsByConversation: {},

    addMarketplaceWarning: (conversationId, warning) =>
      set((state) => {
        const dismissed = dismissedWarnings(conversationId);
        if (dismissed.includes(warning.eventId)) {
          return state;
        }
        const seen = state.seenEventIdsByConversation[conversationId] ?? [];
        if (seen.includes(warning.eventId)) {
          // A replay (reconnect): already shown, replaced or dismissed.
          return state;
        }
        const current = state.warningsByConversation[conversationId] ?? [];
        // One warning per marketplace: a newer failure replaces the older.
        const next = [
          ...current.filter((w) => w.name !== warning.name),
          warning,
        ];
        return {
          warningsByConversation: {
            ...state.warningsByConversation,
            [conversationId]: next,
          },
          seenEventIdsByConversation: {
            ...state.seenEventIdsByConversation,
            [conversationId]: [...seen, warning.eventId],
          },
        };
      }),

    dismissMarketplaceWarning: (conversationId, eventId) =>
      set((state) => {
        const dismissed = dismissedWarnings(conversationId);
        if (!dismissed.includes(eventId)) {
          setConversationState(conversationId, {
            dismissedMarketplaceWarnings: [...dismissed, eventId],
          });
        }
        const current = state.warningsByConversation[conversationId] ?? [];
        return {
          warningsByConversation: {
            ...state.warningsByConversation,
            [conversationId]: current.filter((w) => w.eventId !== eventId),
          },
        };
      }),
  }),
);

const NO_WARNINGS: MarketplaceLoadWarning[] = [];

export function useMarketplaceWarnings(
  conversationId: string | undefined,
): MarketplaceLoadWarning[] {
  return useMarketplaceWarningStore((state) =>
    conversationId
      ? (state.warningsByConversation[conversationId] ?? NO_WARNINGS)
      : NO_WARNINGS,
  );
}
