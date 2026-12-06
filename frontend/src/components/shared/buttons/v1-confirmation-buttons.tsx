import { useCallback, useEffect } from "react";
import { useTranslation } from "react-i18next";
import { I18nKey } from "#/i18n/declaration";
import { AgentState } from "#/types/agent-state";
import { ActionTooltip } from "../action-tooltip";
import { RiskAlert } from "#/components/shared/risk-alert";
import WarningIcon from "#/icons/u-warning.svg?react";
import { useEventMessageStore } from "#/stores/event-message-store";
import { useEventStore } from "#/stores/use-event-store";
import { isV1Event, isActionEvent } from "#/types/v1/type-guards";
import { useActiveConversation } from "#/hooks/query/use-active-conversation";
import { useAgentState } from "#/hooks/use-agent-state";
import { useRespondToConfirmation } from "#/hooks/mutation/use-respond-to-confirmation";
import { useConfig } from "#/hooks/query/use-config";
import { useConfirmationState } from "#/hooks/query/use-confirmation-state";
import { resolveConfirmationRoute } from "#/utils/confirmation-route";
import { SecurityRisk } from "#/types/v1/core/base/common";

export function V1ConfirmationButtons() {
  const v1SubmittedEventIds = useEventMessageStore(
    (state) => state.v1SubmittedEventIds,
  );
  const addV1SubmittedEventId = useEventMessageStore(
    (state) => state.addV1SubmittedEventId,
  );

  const { t } = useTranslation();
  const { data: conversation } = useActiveConversation();
  const { curAgentState } = useAgentState();
  const { mutate: respondToConfirmation } = useRespondToConfirmation();
  const { data: config } = useConfig();
  const attributionEnabled =
    !!config?.feature_flags?.enable_explicit_confirmation_attribution;
  const events = useEventStore((state) => state.events);

  const awaitingAction = events
    .filter(isV1Event)
    .slice()
    .reverse()
    .find((ev) => {
      if (ev.source !== "agent") return false;
      return curAgentState === AgentState.AWAITING_USER_CONFIRMATION;
    });

  const confirmationState = useConfirmationState(
    conversation?.id,
    awaitingAction?.id,
    attributionEnabled,
  );
  const route = resolveConfirmationRoute({
    attributionEnabled,
    state: confirmationState.data,
    isLoading: confirmationState.isLoading,
    isError: confirmationState.isError,
  });

  const handleConfirmation = useCallback(
    (accept: boolean) => {
      // A blocked route never sends anything, directly or otherwise.
      if (!awaitingAction || !conversation || route.kind === "blocked") {
        return;
      }

      addV1SubmittedEventId(awaitingAction.id);

      if (route.kind === "managed") {
        respondToConfirmation({
          route: "managed",
          conversationId: conversation.id,
          requestId: route.requestId,
          accept,
        });
        return;
      }

      respondToConfirmation({
        route: "direct",
        conversationId: conversation.id,
        conversationUrl: conversation.conversation_url || "",
        sessionApiKey: conversation.session_api_key,
        accept,
      });
    },
    [
      awaitingAction,
      conversation,
      addV1SubmittedEventId,
      respondToConfirmation,
      route,
    ],
  );

  useEffect(() => {
    if (!awaitingAction) {
      return undefined;
    }

    const handleCancelShortcut = (event: KeyboardEvent) => {
      if (event.shiftKey && event.metaKey && event.key === "Backspace") {
        event.preventDefault();
        handleConfirmation(false);
      }
    };

    const handleContinueShortcut = (event: KeyboardEvent) => {
      if (event.metaKey && event.key === "Enter") {
        event.preventDefault();
        handleConfirmation(true);
      }
    };

    const handleKeyDown = (event: KeyboardEvent) => {
      // Cancel: Shift+Cmd+Backspace (⇧⌘⌫)
      handleCancelShortcut(event);
      // Continue: Cmd+Enter (⌘↩)
      handleContinueShortcut(event);
    };

    document.addEventListener("keydown", handleKeyDown);

    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [awaitingAction, handleConfirmation]);

  if (
    curAgentState !== AgentState.AWAITING_USER_CONFIRMATION ||
    !awaitingAction ||
    v1SubmittedEventIds.includes(awaitingAction.id)
  ) {
    return null;
  }

  // Only ActionEvent has security_risk
  const risk = isActionEvent(awaitingAction)
    ? awaitingAction.security_risk
    : SecurityRisk.UNKNOWN;

  const isHighRisk = risk === SecurityRisk.HIGH;

  return (
    <div className="flex flex-col gap-2 pt-4">
      {isHighRisk && (
        <RiskAlert
          content={t(I18nKey.CHAT_INTERFACE$HIGH_RISK_WARNING)}
          icon={<WarningIcon width={16} height={16} color="#fff" />}
          severity="high"
          title={t(I18nKey.COMMON$HIGH_RISK)}
        />
      )}
      <div className="flex justify-between items-center">
        <p className="text-sm font-normal text-white">
          {t(I18nKey.CHAT_INTERFACE$USER_ASK_CONFIRMATION)}
        </p>
        {route.kind !== "blocked" && (
          <div className="flex items-center gap-3">
            <ActionTooltip
              type="reject"
              onClick={() => handleConfirmation(false)}
            />
            <ActionTooltip
              type="confirm"
              onClick={() => handleConfirmation(true)}
            />
          </div>
        )}
      </div>
      {route.kind === "blocked" && route.reason !== "loading" && (
        <div
          data-testid="confirmation-blocked"
          className="flex justify-between items-center gap-3"
        >
          <p className="text-sm font-normal text-white">
            {t(
              route.reason === "unsupported"
                ? I18nKey.CHAT_INTERFACE$CONFIRMATION_UNSUPPORTED
                : I18nKey.CHAT_INTERFACE$CONFIRMATION_STATE_UNAVAILABLE,
            )}
          </p>
          {route.reason === "refresh" && (
            <button
              type="button"
              data-testid="confirmation-refresh-button"
              className="rounded px-2 h-6.5 text-sm font-medium leading-5 cursor-pointer hover:opacity-80 bg-white text-[#0D0F11]"
              onClick={() => confirmationState.refetch()}
            >
              {t(I18nKey.BUTTON$REFRESH)}
            </button>
          )}
        </div>
      )}
    </div>
  );
}
