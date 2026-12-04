import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { expect, it, vi } from "vitest";
import { QueuedMessageRecovery } from "#/components/features/chat/queued-message-recovery";
import { I18nKey } from "#/i18n/declaration";
import { server } from "#/mocks/node";
import type { UnresolvedPendingMessage } from "#/api/pending-message-service/pending-message-service.types";

const activeConversation = vi.hoisted(() => ({ trajectoryIngress: false }));

vi.mock("#/hooks/query/use-user-conversation", () => ({
  useUserConversation: () => ({
    data: {
      sandbox_status: "RUNNING",
      trajectory_ingress: activeConversation.trajectoryIngress,
    },
  }),
}));

const conversationId = "queued-message-conversation";
const url = `*/api/v1/conversations/${conversationId}/pending-messages`;

function renderRecovery() {
  const queryClient = new QueryClient();
  const view = render(
    <QueryClientProvider client={queryClient}>
      <QueuedMessageRecovery conversationId={conversationId} />
    </QueryClientProvider>,
  );
  return { ...view, queryClient };
}

it("retries an unsent message and lets the owner resolve an unconfirmed send", async () => {
  activeConversation.trajectoryIngress = false;
  let messages: UnresolvedPendingMessage[] = [
    {
      id: "uncertain",
      content: [
        { type: "text", text: "Check the conversation for this message" },
      ],
      delivery_status: "unconfirmed",
    },
    {
      id: "unsent",
      content: [{ type: "text", text: "This message can be retried" }],
      delivery_status: "retryable",
    },
  ];
  const actions: string[] = [];
  server.use(
    http.get(url, () => HttpResponse.json(messages)),
    http.post(`${url}/unsent/retry`, () => {
      actions.push("retry unsent");
      messages = messages.filter((message) => message.id !== "unsent");
      return new HttpResponse(null, { status: 204 });
    }),
    http.post(`${url}/uncertain/resolve`, () => {
      actions.push("resolve uncertain");
      messages = [];
      return new HttpResponse(null, { status: 204 });
    }),
  );

  const user = userEvent.setup();
  renderRecovery();
  const summary = await screen.findByText(
    `${I18nKey.CHAT_INTERFACE$QUEUED_MESSAGES_NEED_ATTENTION} (2)`,
  );
  await user.click(summary);
  const [unconfirmed, retryable] = screen.getAllByRole("listitem");
  expect(unconfirmed).toHaveTextContent(
    I18nKey.CHAT_INTERFACE$QUEUED_MESSAGE_UNCONFIRMED,
  );
  expect(
    within(unconfirmed).queryByRole("button", {
      name: I18nKey.CONVERSATION$RETRY,
    }),
  ).toBeNull();
  await user.click(
    within(retryable).getByRole("button", { name: I18nKey.CONVERSATION$RETRY }),
  );
  await screen.findByText(
    `${I18nKey.CHAT_INTERFACE$QUEUED_MESSAGES_NEED_ATTENTION} (1)`,
  );
  await user.click(
    screen.getByRole("button", {
      name: I18nKey.CHAT_INTERFACE$RESOLVE_QUEUED_MESSAGE,
    }),
  );
  await waitFor(() => {
    expect(screen.queryByRole("list")).toBeNull();
  });
  expect(actions).toEqual(["retry unsent", "resolve uncertain"]);
});

it("skips ordinary queue recovery for an enrolled conversation", () => {
  activeConversation.trajectoryIngress = true;
  const list = vi.fn(() => HttpResponse.json([]));
  server.use(http.get(url, list));
  const { container, queryClient } = renderRecovery();
  expect(container).toBeEmptyDOMElement();
  expect(
    queryClient.getQueryState(["pending-messages", conversationId]),
  ).toMatchObject({ fetchStatus: "idle" });
  expect(list).not.toHaveBeenCalled();
});
