import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { HookExecutionEventMessage } from "#/components/shared/hook-execution-event-message";
import { I18nKey } from "#/i18n/declaration";
import { HookExecutionEvent, V1ExecutionStatus } from "#/types/v1/core";

const DETAIL_LABEL_KEYS = [
  I18nKey.HOOK$COMMAND,
  I18nKey.HOOK$EXIT_CODE,
  I18nKey.HOOK$BLOCKED_REASON,
  I18nKey.HOOK$CONTEXT,
  I18nKey.HOOK$ERROR,
  I18nKey.HOOK$OUTPUT,
  I18nKey.HOOK$STDERR,
];

const createHookEvent = (
  overrides: Partial<HookExecutionEvent> = {},
): HookExecutionEvent => ({
  id: "hook-event-1",
  timestamp: new Date().toISOString(),
  source: "hook",
  kind: "HookExecutionEvent",
  hook_event_type: "PreToolUse",
  hook_command: "echo hello",
  success: true,
  blocked: false,
  exit_code: 0,
  reason: null,
  tool_name: "execute_bash",
  action_id: null,
  message_id: null,
  stdout: null,
  stderr: null,
  error: null,
  additional_context: null,
  hook_input: null,
  ...overrides,
});

const renderExpandedHookEvent = async (event: HookExecutionEvent) => {
  render(<HookExecutionEventMessage event={event} />);
  await userEvent.setup().click(screen.getByLabelText("Expand"));
};

describe("HookExecutionEventMessage", () => {
  it("renders every detail label with the AA-contrast ink used by the details container", async () => {
    await renderExpandedHookEvent(
      createHookEvent({
        success: false,
        blocked: true,
        exit_code: 2,
        reason: "denied",
        stdout: "stdout output",
        stderr: "stderr output",
        error: "boom",
        additional_context: "context",
      }),
    );

    // text-neutral-400 is 7.3:1 on the dark chat background; text-neutral-500
    // is 3.78:1 and fails the 4.5:1 WCAG AA minimum for this text size.
    for (const key of DETAIL_LABEL_KEYS) {
      const label = screen.getByText(`${key}:`);
      expect(label).toHaveClass("text-neutral-400");
      expect(label).not.toHaveClass("text-neutral-500");
    }
  });

  it("renders nothing for an event from another event family", () => {
    const { container } = render(
      <HookExecutionEventMessage
        event={{
          id: "state-event-1",
          timestamp: new Date().toISOString(),
          source: "environment",
          kind: "ConversationStateUpdateEvent",
          key: "execution_status",
          value: V1ExecutionStatus.IDLE,
        }}
      />,
    );

    expect(container).toBeEmptyDOMElement();
  });
});
