import { useMutation } from "@tanstack/react-query";
import EventService from "#/api/event-service/event-service.api";
import type { ConfirmationResponseRequest } from "#/api/event-service/event-service.types";

interface DirectConfirmationVariables {
  route: "direct";
  conversationId: string;
  conversationUrl: string;
  sessionApiKey?: string | null;
  accept: boolean;
}

interface ManagedConfirmationVariables {
  route: "managed";
  conversationId: string;
  /** Pending request id reported by the App Server's confirmation state. */
  requestId: string;
  accept: boolean;
}

export type RespondToConfirmationVariables =
  | DirectConfirmationVariables
  | ManagedConfirmationVariables;

export const useRespondToConfirmation = () =>
  useMutation({
    mutationKey: ["respond-to-confirmation"],
    mutationFn: async (variables: RespondToConfirmationVariables) => {
      if (variables.route === "managed") {
        // A managed decision never falls back to the direct path.
        if (!variables.requestId) {
          throw new Error("A managed confirmation needs a request id");
        }
        return EventService.submitExplicitConfirmationDecision(
          variables.conversationId,
          { request_id: variables.requestId, accept: variables.accept },
        );
      }

      const request: ConfirmationResponseRequest = {
        accept: variables.accept,
      };

      return EventService.respondToConfirmation(
        variables.conversationId,
        variables.conversationUrl,
        request,
        variables.sessionApiKey,
      );
    },
  });
