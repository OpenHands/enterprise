import { BaseEvent } from "../base/event";

/**
 * SDK explicit tool-confirmation decision (ExplicitConfirm).
 *
 * The SDK contract: payload-free (no tool arguments, no free-text reason),
 * source "user" for a submitted decision or "environment" for one the system
 * made (a pending request superseded), and no authenticated actor claim.
 *
 * Only the fields below are ever read. They are optional because older or
 * newer agent servers may omit them; anything else on the payload is ignored
 * and never rendered.
 */
export interface ConfirmationDecisionEvent extends BaseEvent {
  kind: "ConfirmationDecisionEvent";
  source: "user" | "environment";
  request_id?: string;
  decision?: string | boolean | null;
  accept?: boolean | null;
  decided_at?: string | null;
}
