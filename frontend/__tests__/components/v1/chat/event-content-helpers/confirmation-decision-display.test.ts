import { describe, expect, it } from "vitest";
import { getConfirmationDecisionDisplay } from "#/components/v1/chat/event-content-helpers/confirmation-decision-display";
import { ConfirmationDecisionEvent } from "#/types/v1/core";

const makeEvent = (
  overrides: Partial<ConfirmationDecisionEvent> = {},
): ConfirmationDecisionEvent => ({
  kind: "ConfirmationDecisionEvent",
  id: "decision-event-1",
  timestamp: "2026-12-03T10:00:05Z",
  source: "user",
  request_id: "req-1",
  decision: "accept",
  decided_at: "2026-12-03T10:00:04Z",
  ...overrides,
});

describe("getConfirmationDecisionDisplay", () => {
  it.each([
    ["accept", "approved"],
    ["approved", "approved"],
    ["APPROVE", "approved"],
    ["reject", "rejected"],
    ["denied", "rejected"],
  ])("maps a user decision %s to %s", (decision, outcome) => {
    expect(getConfirmationDecisionDisplay(makeEvent({ decision })).outcome).toBe(
      outcome,
    );
  });

  it("accepts boolean decisions and the accept field", () => {
    expect(
      getConfirmationDecisionDisplay(makeEvent({ decision: false })).outcome,
    ).toBe("rejected");
    expect(
      getConfirmationDecisionDisplay(
        makeEvent({ decision: undefined, accept: true }),
      ).outcome,
    ).toBe("approved");
  });

  it("never shows a system decision as a person's approval or rejection", () => {
    for (const decision of ["accept", "reject", undefined]) {
      expect(
        getConfirmationDecisionDisplay(
          makeEvent({ source: "environment", decision }),
        ).outcome,
      ).toBe("superseded");
    }
  });

  it("falls back to a neutral label for an unknown decision", () => {
    expect(
      getConfirmationDecisionDisplay(makeEvent({ decision: "maybe" })).outcome,
    ).toBe("recorded");
    expect(
      getConfirmationDecisionDisplay(makeEvent({ decision: null })).outcome,
    ).toBe("recorded");
  });

  it("uses decided_at, else the event timestamp", () => {
    expect(getConfirmationDecisionDisplay(makeEvent()).at).toBe(
      "2026-12-03T10:00:04Z",
    );
    expect(
      getConfirmationDecisionDisplay(makeEvent({ decided_at: "not a date" })).at,
    ).toBe("2026-12-03T10:00:05Z");
    expect(
      getConfirmationDecisionDisplay(makeEvent({ decided_at: null })).at,
    ).toBe("2026-12-03T10:00:05Z");
  });
});
