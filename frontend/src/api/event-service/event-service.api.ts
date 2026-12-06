import axios from "axios";
import { buildHttpBaseUrl } from "#/utils/websocket-url";
import { buildSessionHeaders } from "#/utils/utils";
import type {
  ConfirmationResponseRequest,
  ConfirmationResponseResponse,
  ConfirmationStateResponse,
  ExplicitConfirmationDecisionRequest,
  ExplicitConfirmationDecisionResponse,
} from "./event-service.types";
import { openHands } from "../open-hands-axios";
import { OpenHandsEvent } from "#/types/v1/core";

class EventService {
  /**
   * Respond to a confirmation request in a V1 conversation
   * @param conversationId The conversation ID
   * @param conversationUrl The conversation URL (e.g., "http://localhost:54928/api/conversations/...")
   * @param request The confirmation response request
   * @param sessionApiKey Session API key for authentication (required for V1)
   * @returns The confirmation response
   */
  static async respondToConfirmation(
    conversationId: string,
    conversationUrl: string,
    request: ConfirmationResponseRequest,
    sessionApiKey?: string | null,
  ): Promise<ConfirmationResponseResponse> {
    const runtimeUrl = buildHttpBaseUrl(conversationUrl);

    const headers = buildSessionHeaders(sessionApiKey);

    const { data } = await axios.post<ConfirmationResponseResponse>(
      `${runtimeUrl}/api/conversations/${conversationId}/events/respond_to_confirmation`,
      request,
      { headers },
    );

    return data;
  }

  /**
   * Submit an explicit confirmation decision through the App Server, which
   * authenticates the caller and forwards it to the conversation's runtime.
   * No runtime URL or session key is sent from the browser on this path.
   */
  static async submitExplicitConfirmationDecision(
    conversationId: string,
    request: ExplicitConfirmationDecisionRequest,
  ): Promise<ExplicitConfirmationDecisionResponse> {
    const { data } = await openHands.post<ExplicitConfirmationDecisionResponse>(
      `/api/v1/app-conversations/${conversationId}/confirmation-decisions`,
      request,
    );
    return data;
  }

  /**
   * The conversation's confirmation mode and pending explicit request, read
   * from its runtime by the App Server.
   */
  static async getConfirmationState(
    conversationId: string,
  ): Promise<ConfirmationStateResponse> {
    const { data } = await openHands.get<ConfirmationStateResponse>(
      `/api/v1/app-conversations/${conversationId}/confirmation-state`,
    );
    return data;
  }

  /**
   * Get event count for a V1 conversation
   * @param conversationId The conversation ID
   * @param conversationUrl The conversation URL (e.g., "http://localhost:54928/api/conversations/...")
   * @param sessionApiKey Session API key for authentication (required for V1)
   * @returns The event count
   */
  static async getEventCount(
    conversationId: string,
    conversationUrl: string,
    sessionApiKey?: string | null,
  ): Promise<number> {
    const runtimeUrl = buildHttpBaseUrl(conversationUrl);

    const headers = buildSessionHeaders(sessionApiKey);

    const { data } = await axios.get<number>(
      `${runtimeUrl}/api/conversations/${conversationId}/events/count`,
      { headers },
    );
    return data;
  }

  // V1 conversations — App Server REST endpoint
  static async searchEventsV1(
    conversationId: string,
    pageId?: string,
    limit = 100,
  ) {
    const { data } = await openHands.get<{
      items: OpenHandsEvent[];
      next_page_id: string | null;
    }>(`/api/v1/conversation/${conversationId}/events/search`, {
      params: { limit, ...(pageId && { page_id: pageId }) },
      // Surface stalled responses as errors instead of hanging the history
      // load forever (archived conversations have no WebSocket fallback).
      timeout: 60_000,
    });

    return data;
  }
}
export default EventService;
