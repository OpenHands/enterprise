export interface ConfirmationResponseRequest {
  accept: boolean;
  reason?: string;
}

export interface ConfirmationResponseResponse {
  success: boolean;
}

/** Body of the App Server's explicit decision endpoint. The server resolves the
 *  actor, org and runtime itself; the body carries only these fields. */
export interface ExplicitConfirmationDecisionRequest {
  request_id: string;
  accept: boolean;
  reason?: string;
}

export interface ExplicitConfirmationDecisionActor {
  /** "human" or "service_account". */
  type: string;
  user_id: string | null;
  display_name: string | null;
}

export interface ExplicitConfirmationDecisionResponse {
  request_id: string;
  decision: "accept" | "reject";
  submission_id: string;
  /** "attributed", "superseded", "not_attributed" or "unknown". Only
   *  "attributed" means `actor` is who decided. */
  attribution: string;
  sdk_decision_id: string | null;
  decided_at: string | null;
  actor: ExplicitConfirmationDecisionActor | null;
}

/** The pending explicit request, ids only. */
export interface PendingExplicitConfirmation {
  request_id: string;
  action_ids: string[];
  tool_call_ids: string[];
}

/** App Server view of a conversation's confirmation state, read from the
 *  runtime on the server. `managed`: decide through the App Server with
 *  `pending.request_id`. `legacy`: the runtime reports explicit confirmation
 *  off, direct path. `unsupported`: anything else (including no authoritative
 *  mode), no decision here. */
export interface ConfirmationStateResponse {
  mode: "managed" | "legacy" | "unsupported";
  pending: PendingExplicitConfirmation | null;
}
