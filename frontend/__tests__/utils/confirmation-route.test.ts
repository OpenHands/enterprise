import { describe, expect, it } from "vitest";
import type { ConfirmationStateResponse } from "#/api/event-service/event-service.types";
import { resolveConfirmationRoute } from "#/utils/confirmation-route";

const pending = {
  request_id: "req-1",
  action_ids: ["a-1"],
  tool_call_ids: ["t-1"],
};

function route(
  state: ConfirmationStateResponse | undefined,
  overrides: Partial<Parameters<typeof resolveConfirmationRoute>[0]> = {},
) {
  return resolveConfirmationRoute({
    attributionEnabled: true,
    state,
    isLoading: false,
    isError: false,
    ...overrides,
  });
}

describe("resolveConfirmationRoute", () => {
  it("keeps the existing direct path when the feature is off", () => {
    expect(
      route(undefined, { attributionEnabled: false, isError: true }),
    ).toEqual({ kind: "direct" });
  });

  it("uses the App Server with the server-reported pending request id", () => {
    expect(route({ mode: "managed", pending })).toEqual({
      kind: "managed",
      requestId: "req-1",
    });
  });

  it("uses the direct path only for a positively identified legacy runtime", () => {
    expect(route({ mode: "legacy", pending: null })).toEqual({
      kind: "direct",
    });
  });

  it.each([
    [{ mode: "managed", pending: null }, "refresh"],
    [{ mode: "managed", pending: { ...pending, request_id: "" } }, "refresh"],
    [{ mode: "unsupported", pending }, "unsupported"],
    [{ mode: "unsupported", pending: null }, "unsupported"],
  ] as [ConfirmationStateResponse, string][])(
    "blocks the decision for %o",
    (state, reason) => {
      expect(route(state)).toEqual({ kind: "blocked", reason });
    },
  );

  it("blocks while the state is loading", () => {
    expect(route(undefined, { isLoading: true })).toEqual({
      kind: "blocked",
      reason: "loading",
    });
  });

  it("asks for a refresh when the state could not be read", () => {
    expect(route(undefined, { isError: true })).toEqual({
      kind: "blocked",
      reason: "refresh",
    });
    expect(route(undefined)).toEqual({ kind: "blocked", reason: "refresh" });
  });

  it("blocks an unknown mode instead of guessing", () => {
    expect(
      route({
        mode: "something-new",
        pending,
      } as unknown as ConfirmationStateResponse),
    ).toEqual({ kind: "blocked", reason: "unsupported" });
  });
});
