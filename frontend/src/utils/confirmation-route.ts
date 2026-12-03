import type { ConfirmationStateResponse } from "#/api/event-service/event-service.types";

export type ConfirmationRoute =
  | { kind: "direct" }
  | { kind: "managed"; requestId: string }
  | { kind: "blocked"; reason: "loading" | "refresh" | "unsupported" };

interface ResolveConfirmationRouteInput {
  /** EXPLICIT_CONFIRMATION_ATTRIBUTION_ENABLED from the web client config. */
  attributionEnabled: boolean;
  state: ConfirmationStateResponse | undefined;
  isLoading: boolean;
  isError: boolean;
}

/**
 * Where a confirmation decision may go.
 *
 * With the feature off, the existing direct path is unchanged. With it on, the
 * direct path is used only for a runtime the App Server positively identified
 * as legacy; a managed decision needs the server-reported pending request id.
 * Missing, failed or unresolved data blocks the decision (the UI offers a
 * refresh) instead of falling back to an unattributed direct approval.
 */
export function resolveConfirmationRoute({
  attributionEnabled,
  state,
  isLoading,
  isError,
}: ResolveConfirmationRouteInput): ConfirmationRoute {
  if (!attributionEnabled) return { kind: "direct" };
  if (isLoading) return { kind: "blocked", reason: "loading" };
  if (isError || !state) return { kind: "blocked", reason: "refresh" };
  if (state.mode === "legacy") return { kind: "direct" };
  if (state.mode === "managed") {
    const requestId = state.pending?.request_id;
    return requestId
      ? { kind: "managed", requestId }
      : { kind: "blocked", reason: "refresh" };
  }
  return { kind: "blocked", reason: "unsupported" };
}
