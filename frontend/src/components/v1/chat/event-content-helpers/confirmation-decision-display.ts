import { ConfirmationDecisionEvent } from "#/types/v1/core";

export type ConfirmationDecisionOutcome =
  | "approved"
  | "rejected"
  | "superseded"
  | "recorded";

export interface ConfirmationDecisionDisplay {
  outcome: ConfirmationDecisionOutcome;
  /** ISO timestamp of the decision (``decided_at``, else the event time). */
  at: string | null;
}

// Same vocabulary the Enterprise decision route accepts from the SDK record.
const ACCEPT_VALUES = new Set(["accept", "accepted", "approve", "approved"]);
const REJECT_VALUES = new Set(["reject", "rejected", "deny", "denied"]);

const parseDecision = (
  event: ConfirmationDecisionEvent,
): "accept" | "reject" | null => {
  const { decision, accept } = event;
  if (typeof decision === "boolean") return decision ? "accept" : "reject";
  if (typeof decision === "string") {
    const lowered = decision.toLowerCase();
    if (ACCEPT_VALUES.has(lowered)) return "accept";
    if (REJECT_VALUES.has(lowered)) return "reject";
    return null;
  }
  if (typeof accept === "boolean") return accept ? "accept" : "reject";
  return null;
};

const validIso = (value: unknown): string | null =>
  typeof value === "string" && !Number.isNaN(Date.parse(value)) ? value : null;

/**
 * What the timeline shows for a decision event. Reads only ``source``, the
 * decision fields and the times; never tool arguments, a reason, or any other
 * payload member. No actor: the SDK event carries no authenticated identity.
 *
 * ``source: "environment"`` is the system (a superseded pending request) and
 * is never shown as a person's approval or rejection.
 */
export const getConfirmationDecisionDisplay = (
  event: ConfirmationDecisionEvent,
): ConfirmationDecisionDisplay => {
  const at = validIso(event.decided_at) ?? validIso(event.timestamp);
  if (event.source === "environment") return { outcome: "superseded", at };
  const decision = parseDecision(event);
  if (decision === "accept") return { outcome: "approved", at };
  if (decision === "reject") return { outcome: "rejected", at };
  return { outcome: "recorded", at };
};
