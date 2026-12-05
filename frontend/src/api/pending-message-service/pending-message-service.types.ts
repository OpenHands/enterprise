/**
 * Types for the pending message service
 */

import type { V1MessageContent } from "../conversation-service/v1-conversation-service.types";

export interface UnresolvedPendingMessage {
  id: string;
  content: V1MessageContent[];
  delivery_status: "retryable" | "unconfirmed";
}

/**
 * Response when queueing a pending message
 */
export interface PendingMessageResponse {
  id: string;
  queued: boolean;
  position: number;
}

/**
 * Request to queue a pending message
 */
export interface QueuePendingMessageRequest {
  role?: "user";
  content: V1MessageContent[];
}
