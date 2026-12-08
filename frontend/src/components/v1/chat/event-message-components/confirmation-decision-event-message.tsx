import { useTranslation } from "react-i18next";
import { I18nKey } from "#/i18n/declaration";
import { ConfirmationDecisionEvent } from "#/types/v1/core";
import {
  ConfirmationDecisionOutcome,
  getConfirmationDecisionDisplay,
} from "../event-content-helpers/confirmation-decision-display";

const LABELS: Record<ConfirmationDecisionOutcome, I18nKey> = {
  approved: I18nKey.CHAT_INTERFACE$CONFIRMATION_DECISION_APPROVED,
  rejected: I18nKey.CHAT_INTERFACE$CONFIRMATION_DECISION_REJECTED,
  superseded: I18nKey.CHAT_INTERFACE$CONFIRMATION_DECISION_SUPERSEDED,
  recorded: I18nKey.CHAT_INTERFACE$CONFIRMATION_DECISION_RECORDED,
};

const TONE: Record<ConfirmationDecisionOutcome, string> = {
  approved: "text-green-300",
  rejected: "text-red-300",
  superseded: "text-neutral-400",
  recorded: "text-neutral-400",
};

interface ConfirmationDecisionEventMessageProps {
  event: ConfirmationDecisionEvent;
}

/**
 * One timeline line for an explicit confirmation decision: the outcome and
 * when it happened. Deliberately no actor (the SDK event has no verified
 * identity), no tool arguments and no reason.
 */
export function ConfirmationDecisionEventMessage({
  event,
}: ConfirmationDecisionEventMessageProps) {
  const { t, i18n } = useTranslation();
  const { outcome, at } = getConfirmationDecisionDisplay(event);

  return (
    <div
      data-testid="confirmation-decision-event"
      data-outcome={outcome}
      className="flex items-center gap-2 text-xs"
    >
      <span className={TONE[outcome]}>{t(LABELS[outcome])}</span>
      {at && (
        <time dateTime={at} className="text-neutral-500">
          {new Date(at).toLocaleString(i18n.language || undefined)}
        </time>
      )}
    </div>
  );
}
