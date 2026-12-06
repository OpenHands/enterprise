import { describe, expect, it, vi, beforeEach } from "vitest";
import { screen } from "@testing-library/react";
import { renderWithProviders } from "test-utils";
import { EventMessage } from "#/components/v1/chat/event-message";
import { getRenderedV1Events } from "#/components/v1/chat";
import { useAgentState } from "#/hooks/use-agent-state";
import { AgentState } from "#/types/agent-state";
import { OpenHandsEvent } from "#/types/v1/core";

vi.mock("#/hooks/query/use-config", () => ({
  useConfig: () => ({ data: { APP_MODE: "saas" } }),
}));
vi.mock("#/hooks/use-agent-state");
vi.mock("#/hooks/use-conversation-id", () => ({
  useConversationId: () => ({ conversationId: "test-conversation-id" }),
}));

// What the App Server's events search returns after a reload: the stored
// raw SDK payload (an unknown kind is kept verbatim as UnparsedEvent), here
// with hostile extra members the renderer must never show.
const storedPayload = (overrides: Record<string, unknown> = {}) =>
  JSON.stringify({
    kind: "ConfirmationDecisionEvent",
    id: "decision-event-1",
    timestamp: "2026-12-03T10:00:05Z",
    source: "user",
    request_id: "req-1",
    decision: "accept",
    decided_at: "2026-12-03T10:00:04Z",
    decision_id: "sdk-decision-1",
    action_ids: ["action-1"],
    tool_call_ids: ["call_oh_e2e_label"],
    reason: "SECRET-REASON-TEXT",
    arguments: { command: "echo SECRET-ARGUMENT" },
    actor: { display_name: "Unverified Name" },
    ...overrides,
  });

const reload = (overrides: Record<string, unknown> = {}) =>
  JSON.parse(storedPayload(overrides)) as OpenHandsEvent;

const render = (event: OpenHandsEvent) =>
  renderWithProviders(
    <EventMessage
      event={event}
      messages={[]}
      isLastMessage={false}
      isInLast10Actions={false}
    />,
  );

describe("EventMessage - ConfirmationDecisionEvent", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(useAgentState).mockReturnValue({
      curAgentState: AgentState.INIT,
      executionStatus: null,
      isArchived: false,
    });
  });

  it("is kept by the chat filter after a reload", () => {
    const rendered = getRenderedV1Events([reload()]);
    expect(rendered.map((event) => event.id)).toEqual(["decision-event-1"]);
  });

  it("shows an approval with its time", () => {
    render(reload());
    const line = screen.getByTestId("confirmation-decision-event");
    expect(line).toHaveAttribute("data-outcome", "approved");
    expect(
      screen.getByText("CHAT_INTERFACE$CONFIRMATION_DECISION_APPROVED"),
    ).toBeInTheDocument();
    expect(line.querySelector("time")).toHaveAttribute(
      "dateTime",
      "2026-12-03T10:00:04Z",
    );
  });

  it("shows a rejection", () => {
    render(reload({ decision: "reject" }));
    expect(screen.getByTestId("confirmation-decision-event")).toHaveAttribute(
      "data-outcome",
      "rejected",
    );
    expect(
      screen.getByText("CHAT_INTERFACE$CONFIRMATION_DECISION_REJECTED"),
    ).toBeInTheDocument();
  });

  it("shows a system supersession apart from human decisions", () => {
    render(reload({ source: "environment", decision: "reject" }));
    expect(screen.getByTestId("confirmation-decision-event")).toHaveAttribute(
      "data-outcome",
      "superseded",
    );
    expect(
      screen.getByText("CHAT_INTERFACE$CONFIRMATION_DECISION_SUPERSEDED"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("CHAT_INTERFACE$CONFIRMATION_DECISION_REJECTED"),
    ).not.toBeInTheDocument();
  });

  it.each(["accept", "reject"])(
    "never shows arguments, reason, ids or an actor (%s)",
    (decision) => {
      const { container } = render(reload({ decision }));
      const text = container.textContent ?? "";
      for (const leaked of [
        "SECRET-REASON-TEXT",
        "SECRET-ARGUMENT",
        "Unverified Name",
        "sdk-decision-1",
        "call_oh_e2e_label",
        "req-1",
      ]) {
        expect(text).not.toContain(leaked);
        expect(container.innerHTML).not.toContain(leaked);
      }
    },
  );

  it("is not rendered for a source outside the SDK contract", () => {
    expect(getRenderedV1Events([reload({ source: "agent" })])).toEqual([]);
  });
});
