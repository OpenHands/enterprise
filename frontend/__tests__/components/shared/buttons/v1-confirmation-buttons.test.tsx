import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { V1ConfirmationButtons } from "#/components/shared/buttons/v1-confirmation-buttons";
import { AgentState } from "#/types/agent-state";

const mutate = vi.fn();
const refetch = vi.fn();
const mocks = vi.hoisted(() => ({
  attributionEnabled: true,
  confirmationState: {
    data: undefined as unknown,
    isLoading: false,
    isError: false,
  },
}));

vi.mock("#/hooks/mutation/use-respond-to-confirmation", () => ({
  useRespondToConfirmation: () => ({ mutate }),
}));
vi.mock("#/hooks/query/use-confirmation-state", () => ({
  useConfirmationState: () => ({ ...mocks.confirmationState, refetch }),
}));
vi.mock("#/hooks/query/use-config", () => ({
  useConfig: () => ({
    data: {
      feature_flags: {
        enable_explicit_confirmation_attribution: mocks.attributionEnabled,
      },
    },
  }),
}));
vi.mock("#/hooks/query/use-active-conversation", () => ({
  useActiveConversation: () => ({
    data: {
      id: "conv-1",
      conversation_url: "http://runtime.test/api/conversations/conv-1",
      session_api_key: "session-key",
    },
  }),
}));
vi.mock("#/hooks/use-agent-state", () => ({
  useAgentState: () => ({
    curAgentState: AgentState.AWAITING_USER_CONFIRMATION,
    isArchived: false,
  }),
}));
vi.mock("#/stores/use-event-store", () => ({
  useEventStore: (select: (state: unknown) => unknown) =>
    select({ events: [{ id: "evt-1", source: "agent" }] }),
}));
vi.mock("#/stores/event-message-store", () => ({
  useEventMessageStore: (select: (state: unknown) => unknown) =>
    select({ v1SubmittedEventIds: [], addV1SubmittedEventId: vi.fn() }),
}));
vi.mock("#/types/v1/type-guards", () => ({
  isV1Event: () => true,
  isActionEvent: () => false,
}));

const pressContinueShortcut = () =>
  fireEvent.keyDown(document, { key: "Enter", metaKey: true });

describe("V1ConfirmationButtons", () => {
  beforeEach(() => {
    mutate.mockReset();
    refetch.mockReset();
    mocks.attributionEnabled = true;
    mocks.confirmationState = {
      data: undefined,
      isLoading: false,
      isError: false,
    };
  });

  it("approves a managed request through the App Server with the server's request id", () => {
    mocks.confirmationState.data = {
      mode: "managed",
      pending: { request_id: "req-1", action_ids: [], tool_call_ids: [] },
    };
    render(<V1ConfirmationButtons />);

    fireEvent.click(screen.getByTestId("action-confirm-button"));

    expect(mutate).toHaveBeenCalledWith({
      route: "managed",
      conversationId: "conv-1",
      requestId: "req-1",
      accept: true,
    });
  });

  it("disables approval and offers a refresh when the managed request is unresolved", () => {
    mocks.confirmationState.data = { mode: "managed", pending: null };
    render(<V1ConfirmationButtons />);

    expect(screen.queryByTestId("action-confirm-button")).toBeNull();
    expect(screen.queryByTestId("action-reject-button")).toBeNull();
    expect(
      screen.getByText("CHAT_INTERFACE$CONFIRMATION_STATE_UNAVAILABLE"),
    ).toBeInTheDocument();
    pressContinueShortcut();
    expect(mutate).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId("confirmation-refresh-button"));
    expect(refetch).toHaveBeenCalled();
  });

  it("disables approval when the state could not be read", () => {
    mocks.confirmationState.isError = true;
    render(<V1ConfirmationButtons />);

    expect(screen.queryByTestId("action-confirm-button")).toBeNull();
    pressContinueShortcut();
    expect(mutate).not.toHaveBeenCalled();
  });

  it("disables approval for an explicit runtime without the managed contract", () => {
    mocks.confirmationState.data = {
      mode: "unsupported",
      pending: { request_id: "req-1", action_ids: [], tool_call_ids: [] },
    };
    render(<V1ConfirmationButtons />);

    expect(screen.queryByTestId("action-confirm-button")).toBeNull();
    expect(
      screen.getByText("CHAT_INTERFACE$CONFIRMATION_UNSUPPORTED"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("confirmation-refresh-button")).toBeNull();
    pressContinueShortcut();
    expect(mutate).not.toHaveBeenCalled();
  });

  it("uses the direct path for a positively identified legacy runtime", () => {
    mocks.confirmationState.data = { mode: "legacy", pending: null };
    render(<V1ConfirmationButtons />);

    fireEvent.click(screen.getByTestId("action-reject-button"));

    expect(mutate).toHaveBeenCalledWith(
      expect.objectContaining({ route: "direct", accept: false }),
    );
  });

  it("keeps the direct path unchanged when the feature is off", () => {
    mocks.attributionEnabled = false;
    render(<V1ConfirmationButtons />);

    fireEvent.click(screen.getByTestId("action-confirm-button"));

    expect(mutate).toHaveBeenCalledWith({
      route: "direct",
      conversationId: "conv-1",
      conversationUrl: "http://runtime.test/api/conversations/conv-1",
      sessionApiKey: "session-key",
      accept: true,
    });
  });
});
