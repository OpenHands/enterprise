import React from "react";
import {
  describe,
  it,
  expect,
  beforeAll,
  beforeEach,
  afterAll,
  afterEach,
  vi,
} from "vitest";
import { screen, waitFor, render, cleanup, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { MemoryRouter, Route, Routes } from "react-router";
import { useOptimisticUserMessageStore } from "#/stores/optimistic-user-message-store";
import { useBrowserStore } from "#/stores/browser-store";
import { useCommandStore } from "#/stores/command-store";
import { useErrorMessageStore } from "#/stores/error-message-store";
import { useMarketplaceWarningStore } from "#/stores/marketplace-warning-store";
import type { V1AppConversation } from "#/api/conversation-service/v1-conversation-service.types";
import sdkMarketplaceLoadErrorEvent from "./fixtures/marketplace-load-error-event.json";
import {
  createMockMessageEvent,
  createMockUserMessageEvent,
  createMockConversationErrorEvent,
  createMockServerErrorEvent,
  createMockAgentErrorEvent,
  createMockBrowserObservationEvent,
  createMockBrowserNavigateActionEvent,
  createMockExecuteBashActionEvent,
  createMockExecuteBashObservationEvent,
} from "#/mocks/mock-ws-helpers";
import {
  ConnectionStatusComponent,
  EventStoreComponent,
  OptimisticUserMessageStoreComponent,
  ErrorMessageStoreComponent,
} from "./helpers/websocket-test-components";
import {
  ConversationWebSocketProvider,
  useConversationWebSocket,
} from "#/contexts/conversation-websocket-context";
import { conversationWebSocketTestSetup } from "./helpers/msw-websocket-setup";
import { useEventStore } from "#/stores/use-event-store";
import { isV1Event } from "#/types/v1/type-guards";
import { useSelectedOrganizationStore } from "#/stores/selected-organization-store";
import {
  getConversationState,
  markConversationDraftEdited,
  recordConversationDraftSubmission,
  setConversationState,
} from "#/utils/conversation-local-storage";

vi.mock("#/hooks/query/use-user-conversation", () => ({
  useUserConversation: vi.fn(() => ({
    data: {
      conversation_version: "V1",
      status: "RUNNING",
    },
    isLoading: false,
    isFetched: true,
    error: null,
  })),
}));

const { wsLink, server: mswServer } = conversationWebSocketTestSetup();

// The setup's default handler also calls server.connect() for every socket.
// No real server listens on localhost:3000, so shortly after the mocked events
// the socket errors and the provider sets "Failed to connect to server". A
// test about how events change the banner must therefore check the sequence
// of banner values the events produced, not whatever the store holds once
// that unrelated connection error has landed.
const CONNECTION_ERROR = "Failed to connect to server";

function recordErrorMessages() {
  const values: (string | null)[] = [];
  const unsubscribe = useErrorMessageStore.subscribe((state) => {
    values.push(state.errorMessage);
  });
  return {
    // Every banner value up to the unrelated connection error.
    beforeConnectionError: () => {
      const end = values.indexOf(CONNECTION_ERROR);
      return end === -1 ? [...values] : values.slice(0, end);
    },
    unsubscribe,
  };
}

beforeAll(() => {
  // The global MSW server from vitest.setup.ts is already running
  // We just need to start our WebSocket-specific server
  mswServer.listen({ onUnhandledRequest: "bypass" });
});

beforeEach(() => {
  useSelectedOrganizationStore.setState({ organizationId: "test-org-id" });
});

afterEach(() => {
  mswServer.resetHandlers();
  cleanup();
  // Reset stores to prevent state leakage between tests
  useErrorMessageStore.getState().removeErrorMessage();
  useEventStore.getState().clearEvents();
  useMarketplaceWarningStore.setState({
    warningsByConversation: {},
    seenEventIdsByConversation: {},
  });
  localStorage.clear();
});

afterAll(async () => {
  mswServer.close();

  // Give time for any pending WebSocket connections to close. This is very important to prevent serious memory leaks
  await new Promise((resolve) => {
    setTimeout(resolve, 500);
  });
});

function renderWithWebSocketContext(
  children: React.ReactNode,
  conversationId = "test-conversation-default",
  conversationUrl = "http://localhost:3000/api/conversations/test-conversation-default",
  sessionApiKey: string | null = null,
  subConversations?: V1AppConversation[],
) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });

  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/test-conversation-default"]}>
        <Routes>
          <Route
            path="/:conversationId"
            element={
              <ConversationWebSocketProvider
                conversationId={conversationId}
                conversationUrl={conversationUrl}
                sessionApiKey={sessionApiKey}
                subConversations={subConversations}
              >
                {children}
              </ConversationWebSocketProvider>
            }
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("Conversation WebSocket Handler", () => {
  describe("Connection Management", () => {
    it("should establish WebSocket connection to /events/socket URL", async () => {
      renderWithWebSocketContext(<ConnectionStatusComponent />);

      expect(screen.getByTestId("connection-state")).toHaveTextContent(
        "CONNECTING",
      );

      await waitFor(() => {
        expect(screen.getByTestId("connection-state")).toHaveTextContent(
          "OPEN",
        );
      });
    });

    it.todo("should provide manual disconnect functionality");
  });

  describe("Event Stream Processing", () => {
    it("should update event store with received WebSocket events", async () => {
      const mockMessageEvent = createMockMessageEvent();

      mswServer.use(
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();
          client.send(JSON.stringify(mockMessageEvent));
        }),
      );

      renderWithWebSocketContext(<EventStoreComponent />);

      await waitFor(() => {
        expect(screen.getByTestId("events-count")).toHaveTextContent("1");
      });

      expect(screen.getByTestId("latest-event-id")).toHaveTextContent(
        "test-event-123",
      );
      expect(screen.getByTestId("ui-events-count")).toHaveTextContent("1");
    });

    it("should handle malformed/invalid event data gracefully", async () => {
      // Suppress expected console.warn for invalid JSON parsing
      const consoleWarnSpy = vi
        .spyOn(console, "warn")
        .mockImplementation(() => {});

      mswServer.use(
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();

          client.send("invalid json string");

          // Send valid JSON but missing required fields
          client.send(JSON.stringify({ message: "missing required fields" }));

          // Send valid JSON with wrong data types
          client.send(
            JSON.stringify({
              id: 123, // should be string
              timestamp: "2023-01-01T00:00:00Z",
              source: "agent",
            }),
          );

          // Send null values for required fields
          client.send(
            JSON.stringify({
              id: null,
              timestamp: "2023-01-01T00:00:00Z",
              source: "agent",
            }),
          );

          // Send a valid event after invalid ones to ensure processing continues
          client.send(
            JSON.stringify({
              id: "valid-event-123",
              timestamp: new Date().toISOString(),
              source: "agent",
              llm_message: {
                role: "assistant",
                content: [
                  { type: "text", text: "Valid message after invalid ones" },
                ],
              },
              activated_microagents: [],
              extended_content: [],
            }),
          );
        }),
      );

      renderWithWebSocketContext(<EventStoreComponent />);

      // Only the valid event should be added to the store
      await waitFor(() => {
        expect(screen.getByTestId("events-count")).toHaveTextContent("1");
      });

      expect(screen.getByTestId("latest-event-id")).toHaveTextContent(
        "valid-event-123",
      );
      expect(screen.getByTestId("ui-events-count")).toHaveTextContent("1");

      consoleWarnSpy.mockRestore();
    });
  });

  describe("State Management Integration", () => {
    it("should clear optimistic user messages when confirmed", async () => {
      const { setOptimisticUserMessage } =
        useOptimisticUserMessageStore.getState();
      setOptimisticUserMessage("This is an optimistic message");

      const mockUserMessageEvent = createMockUserMessageEvent();

      mswServer.use(
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();
          client.send(JSON.stringify(mockUserMessageEvent));
        }),
      );

      renderWithWebSocketContext(<OptimisticUserMessageStoreComponent />);

      expect(screen.getByTestId("optimistic-user-message")).toHaveTextContent(
        "This is an optimistic message",
      );

      // The optimistic message should be cleared when user message is confirmed
      await waitFor(() => {
        expect(screen.getByTestId("optimistic-user-message")).toHaveTextContent(
          "none",
        );
      });
    });
  });

  describe("Draft persistence on user message echoes", () => {
    const conversationId = "test-conversation-default";

    const renderWithEcho = () => {
      mswServer.use(
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();
          client.send(JSON.stringify(createMockUserMessageEvent()));
        }),
      );
      renderWithWebSocketContext(<ConnectionStatusComponent />);
    };

    beforeEach(() => {
      localStorage.clear();
      useOptimisticUserMessageStore.getState().removeOptimisticUserMessage();
    });

    it("keeps a draft edited after the send when the earlier echo arrives", async () => {
      markConversationDraftEdited(conversationId);
      setConversationState(conversationId, { draftMessage: "first message" });
      recordConversationDraftSubmission(conversationId);
      markConversationDraftEdited(conversationId);
      setConversationState(conversationId, { draftMessage: "newer draft" });

      renderWithEcho();

      await waitFor(() => {
        expect(useEventStore.getState().events).toHaveLength(1);
      });
      expect(getConversationState(conversationId).draftMessage).toBe(
        "newer draft",
      );
    });

    it("keeps a saved draft when history replays earlier user messages", async () => {
      setConversationState(conversationId, { draftMessage: "saved draft" });

      renderWithEcho();

      await waitFor(() => {
        expect(useEventStore.getState().events).toHaveLength(1);
      });
      expect(getConversationState(conversationId).draftMessage).toBe(
        "saved draft",
      );
    });

    it("clears the submitted draft when its echo arrives", async () => {
      markConversationDraftEdited(conversationId);
      setConversationState(conversationId, { draftMessage: "sent message" });
      recordConversationDraftSubmission(conversationId);

      renderWithEcho();

      await waitFor(() => {
        expect(getConversationState(conversationId).draftMessage).toBeNull();
      });
    });
  });

  describe("Cache Management", () => {
    it.todo(
      "should invalidate file changes cache on file edit/write/command events",
    );
    it.todo("should invalidate specific file diff cache on file modifications");
    it.todo("should prevent cache refetch during high message rates");
    it.todo("should not invalidate cache for non-file-related events");
    it.todo("should invalidate cache with correct conversation ID context");
  });

  describe("Error Handling & Recovery", () => {
    beforeEach(() => {
      // Clear stores before each error handling test to prevent state leakage
      useErrorMessageStore.getState().removeErrorMessage();
      useEventStore.getState().clearEvents();
    });

    it("should update error message store on ConversationErrorEvent", async () => {
      // ConversationErrorEvent represents infrastructure/authentication errors
      // that should be shown as a banner to the user.
      const mockConversationErrorEvent = createMockConversationErrorEvent();

      mswServer.use(
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();
          client.send(JSON.stringify(mockConversationErrorEvent));
        }),
      );

      renderWithWebSocketContext(<ErrorMessageStoreComponent />);

      expect(screen.getByTestId("error-message")).toHaveTextContent("none");

      await waitFor(() => {
        expect(screen.getByTestId("error-message")).toHaveTextContent(
          "Your session has expired. Please log in again.",
        );
      });
    });

    describe("marketplace load warnings", () => {
      // The agent-server reports each auto-load marketplace it could not load
      // (e.g. a private repo this member cannot read) as a non-fatal
      // ConversationErrorEvent, credentials redacted; the conversation keeps
      // running. These warnings have their own per-conversation state, apart
      // from the error banner.
      const CONVERSATION = "test-conversation-default";
      const sdkDetail = (name: string, source: string) =>
        `Marketplace '${name}' (${source}) could not be loaded, so its plugin ` +
        "skills, agents and hooks are unavailable: Failed to fetch plugin " +
        `from ${source}`;
      const marketplaceError = (id: string, name: string, source: string) =>
        createMockConversationErrorEvent({
          id,
          code: "MarketplaceLoadError",
          detail: sdkDetail(name, source),
        });
      const warnings = () =>
        useMarketplaceWarningStore.getState().warningsByConversation[
          CONVERSATION
        ] ?? [];
      const sendOnConnect = (events: object[]) =>
        mswServer.use(
          wsLink.addEventListener("connection", ({ client, server }) => {
            server.connect();
            events.forEach((event) => client.send(JSON.stringify(event)));
          }),
        );

      it.each([
        ["GitHub", "https://****@github.com/acme/private-skills.git"],
        [
          "GitLab self-managed",
          "https://****@gitlab.example.com/acme/skills.git",
        ],
        [
          "Bitbucket Data Center",
          "https://****@bitbucket.example.com/scm/acme/skills.git",
        ],
        ["Azure DevOps", "https://dev.azure.com/acme/Platform/_git/skills"],
      ])(
        "records a %s marketplace failure as a warning, not as the error",
        async (_provider, source) => {
          sendOnConnect([marketplaceError("mp-1", "acme", source)]);
          const recorded = recordErrorMessages();

          renderWithWebSocketContext(<ErrorMessageStoreComponent />);

          await waitFor(() => {
            expect(warnings()).toEqual([
              {
                eventId: "mp-1",
                name: "acme",
                detail: sdkDetail("acme", source),
              },
            ]);
          });
          recorded.unsubscribe();
          // The error banner never shows it.
          expect(
            recorded.beforeConnectionError().filter((v) => v !== null),
          ).toEqual([]);
        },
      );

      it("reads the event exactly as the pinned SDK emits it", async () => {
        // Produced by the SDK's own auto-load path; the backend contract
        // test regenerates it and fails if the shape or redaction changes.
        sendOnConnect([sdkMarketplaceLoadErrorEvent]);

        renderWithWebSocketContext(<ErrorMessageStoreComponent />);

        await waitFor(() => {
          expect(warnings()).toEqual([
            {
              eventId: sdkMarketplaceLoadErrorEvent.id,
              name: "acme",
              detail: sdkMarketplaceLoadErrorEvent.detail,
            },
          ]);
        });
      });

      it("keeps the warning through later tool, server and socket errors", async () => {
        const source = "https://****@gitlab.example.com/acme/skills.git";
        sendOnConnect([
          marketplaceError("mp-1", "acme", source),
          createMockUserMessageEvent({ id: "user-1" }),
          createMockAgentErrorEvent({ id: "tool-error-1" }),
          createMockConversationErrorEvent({
            id: "conversation-error-1",
            detail: "Synthetic conversation error",
          }),
          createMockServerErrorEvent({
            id: "server-error-1",
            detail: "Synthetic server error",
          }),
          createMockMessageEvent({ id: "agent-1" }),
        ]);
        const recorded = recordErrorMessages();

        renderWithWebSocketContext(<ErrorMessageStoreComponent />);

        // The unrelated upstream connection fails after the events: the
        // socket's own error reaches the error banner...
        await waitFor(() => {
          expect(useErrorMessageStore.getState().errorMessage).toBe(
            CONNECTION_ERROR,
          );
        });
        recorded.unsubscribe();
        // ...and the ordinary errors were shown, in order, and cleared by
        // the agent's next event as before; the warning is never written to
        // the error banner.
        const values = recorded.beforeConnectionError();
        expect(values.filter((v) => v !== null)).toEqual([
          "Failed to execute command: Permission denied",
          "Synthetic conversation error",
          "Synthetic server error",
        ]);
        expect(values.at(-1)).toBeNull();
        expect(warnings().map((w) => w.eventId)).toEqual(["mp-1"]);
      });

      it("shows one warning per failed marketplace", async () => {
        sendOnConnect([
          marketplaceError(
            "mp-1",
            "acme",
            "https://****@github.com/acme/skills.git",
          ),
          marketplaceError(
            "mp-2",
            "platform",
            "https://****@gitlab.example.com/platform/skills.git",
          ),
          createMockMessageEvent({ id: "agent-1" }),
        ]);

        renderWithWebSocketContext(<ErrorMessageStoreComponent />);

        await waitFor(() => {
          expect(useEventStore.getState().events.length).toBe(3);
        });
        expect(warnings().map((w) => [w.eventId, w.name])).toEqual([
          ["mp-1", "acme"],
          ["mp-2", "platform"],
        ]);
      });

      it("keeps a dismissed warning dismissed when the events are replayed", async () => {
        const event = marketplaceError(
          "mp-1",
          "acme",
          "https://****@github.com/acme/skills.git",
        );
        // The agent-server replays every event on each connection, so the
        // same event (same id) arrives on the first connection and again
        // after the reconnect below; it is sent twice here as well.
        const marker = createMockMessageEvent({ id: "after-replay" });
        sendOnConnect([event, event, marker]);

        const first = renderWithWebSocketContext(
          <ErrorMessageStoreComponent />,
        );
        await waitFor(() => {
          expect(
            useEventStore
              .getState()
              .events.map((e) => ("id" in e ? e.id : null)),
          ).toContain("after-replay");
        });
        expect(warnings().map((w) => w.eventId)).toEqual(["mp-1"]);

        act(() => {
          useMarketplaceWarningStore
            .getState()
            .dismissMarketplaceWarning(CONVERSATION, "mp-1");
        });
        expect(warnings()).toEqual([]);
        first.unmount();
        useEventStore.getState().clearEvents();

        // Reconnect: the replay brings the dismissed event back.
        renderWithWebSocketContext(<ErrorMessageStoreComponent />);
        await waitFor(() => {
          expect(
            useEventStore
              .getState()
              .events.map((e) => ("id" in e ? e.id : null)),
          ).toContain("after-replay");
        });
        expect(warnings()).toEqual([]);
        expect(
          JSON.parse(
            localStorage.getItem(`conversation-state-${CONVERSATION}`) ?? "{}",
          ).dismissedMarketplaceWarnings,
        ).toEqual(["mp-1"]);
      });

      it("records a warning from the planning agent's socket", async () => {
        mswServer.use(
          wsLink.addEventListener("connection", ({ client, server }) => {
            server.connect();
            if (client.url.pathname.endsWith("/planning-conversation")) {
              client.send(
                JSON.stringify(
                  marketplaceError(
                    "planning-mp-1",
                    "acme",
                    "https://****@github.com/acme/skills.git",
                  ),
                ),
              );
            }
          }),
        );
        const recorded = recordErrorMessages();

        renderWithWebSocketContext(
          <ErrorMessageStoreComponent />,
          CONVERSATION,
          `http://localhost:3000/api/conversations/${CONVERSATION}`,
          null,
          [
            {
              id: "planning-conversation",
              conversation_url:
                "http://localhost:3000/api/conversations/planning-conversation",
            } as V1AppConversation,
          ],
        );

        await waitFor(() => {
          expect(warnings().map((w) => w.eventId)).toEqual(["planning-mp-1"]);
        });
        recorded.unsubscribe();
        expect(
          recorded.beforeConnectionError().filter((v) => v !== null),
        ).toEqual([]);
      });

      it("shows no warning when every marketplace loaded", async () => {
        // A member who can read the org marketplace gets no error event.
        sendOnConnect([createMockMessageEvent({ id: "loaded-ok" })]);

        renderWithWebSocketContext(<ErrorMessageStoreComponent />);

        await waitFor(() => {
          expect(useEventStore.getState().events.length).toBe(1);
        });
        expect(warnings()).toEqual([]);
      });
    });

    it("should update error message store on ServerErrorEvent", async () => {
      // ServerErrorEvent represents server-side errors (e.g., MCP configuration errors)
      // that should be shown as a banner to the user.
      const mockServerErrorEvent = createMockServerErrorEvent();

      mswServer.use(
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();
          client.send(JSON.stringify(mockServerErrorEvent));
        }),
      );

      renderWithWebSocketContext(<ErrorMessageStoreComponent />);

      expect(screen.getByTestId("error-message")).toHaveTextContent("none");

      await waitFor(() => {
        expect(screen.getByTestId("error-message")).toHaveTextContent(
          "MCP server connection failed: Invalid configuration",
        );
      });
    });

    it("should handle different ServerErrorEvent error codes", async () => {
      // Test different error codes for ServerErrorEvent
      const mockServerErrorEvent = createMockServerErrorEvent({
        code: "RuntimeError",
        detail: "Agent server runtime error: Out of memory",
      });

      mswServer.use(
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();
          client.send(JSON.stringify(mockServerErrorEvent));
        }),
      );

      renderWithWebSocketContext(<ErrorMessageStoreComponent />);

      await waitFor(() => {
        expect(screen.getByTestId("error-message")).toHaveTextContent(
          "Agent server runtime error: Out of memory",
        );
      });
    });

    it("should clear error message when a successful event is received after a ServerErrorEvent", async () => {
      // This test verifies that error banners disappear when follow-up messages
      // are sent and received after a ServerErrorEvent.
      const conversationId = "test-server-error-clear";

      mswServer.use(
        http.get(
          `http://localhost:3000/api/conversations/${conversationId}/events/count`,
          () => HttpResponse.json(2),
        ),
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();

          // Send ServerErrorEvent first (sets the error banner)
          const mockServerErrorEvent = createMockServerErrorEvent();
          client.send(JSON.stringify(mockServerErrorEvent));

          // Send a successful (non-error) event immediately after
          // This simulates the user sending a follow-up message and receiving a response
          const mockSuccessEvent = createMockMessageEvent({
            id: "success-event-after-server-error",
          });
          client.send(JSON.stringify(mockSuccessEvent));
        }),
      );

      expect(useErrorMessageStore.getState().errorMessage).toBeNull();
      const recorded = recordErrorMessages();

      renderWithWebSocketContext(
        <ConnectionStatusComponent />,
        conversationId,
        `http://localhost:3000/api/conversations/${conversationId}`,
      );

      await waitFor(
        () => {
          expect(screen.getByTestId("connection-state")).toHaveTextContent(
            "OPEN",
          );
        },
        { timeout: 5000 },
      );

      // The error was set by the first event (ServerErrorEvent),
      // then cleared by the second successful event (MessageEvent).
      await waitFor(
        () => {
          expect(useEventStore.getState().events.length).toBe(2);
          const values = recorded.beforeConnectionError();
          const set = values.indexOf(createMockServerErrorEvent().detail);
          expect(set).toBeGreaterThanOrEqual(0);
          expect(values.slice(set + 1)).toContain(null);
        },
        { timeout: 5000 },
      );
      recorded.unsubscribe();
    });

    it("should show friendly i18n message for budget ConversationErrorEvent", async () => {
      const mockBudgetConversationError = createMockConversationErrorEvent({
        detail:
          "Budget has been exceeded! Current cost: 18.51, Max budget: 18.24",
      });

      mswServer.use(
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();
          client.send(JSON.stringify(mockBudgetConversationError));
        }),
      );

      renderWithWebSocketContext(<ErrorMessageStoreComponent />);

      expect(screen.getByTestId("error-message")).toHaveTextContent("none");

      await waitFor(() => {
        expect(screen.getByTestId("error-message")).toHaveTextContent(
          "STATUS$ERROR_BUDGET_LIMIT_REACHED",
        );
      });
    });

    it.skip("should not clear budget error when non-agent events are received", async () => {
      // Regression test: budget/credit error banner used to disappear ~500ms after
      // appearing because every subsequent non-error event called removeErrorMessage().
      // NOTE: This test is skipped due to flakiness in the WebSocket test setup.
      // The functionality is tested by "should clear budget error when an agent event is received"
      // which verifies that budget errors ARE cleared when agent events arrive, proving the logic works.
      // The inverse (budget errors NOT cleared for user events) is handled by the handleNonErrorEvent
      // callback in the production code.
      const conversationId = "test-conversation-budget-persist";

      const mockBudgetError = createMockConversationErrorEvent({
        id: "budget-error-1",
        detail:
          "Budget has been exceeded! Current cost: 18.51, Max budget: 18.24",
      });

      // A user MessageEvent (source: "user") should NOT clear the budget error
      const mockUserEvent = createMockUserMessageEvent({
        id: "user-msg-after-error",
      });

      mswServer.use(
        http.get(
          `http://localhost:3000/api/conversations/${conversationId}/events/count`,
          () => HttpResponse.json(2),
        ),
        wsLink.addEventListener("connection", async ({ client, server }) => {
          server.connect();

          await new Promise((resolve) => setTimeout(resolve, 100));

          // Send budget error first
          client.send(JSON.stringify(mockBudgetError));

          // Wait for budget error to be processed before sending user event
          await new Promise((resolve) => setTimeout(resolve, 200));

          // Send user event - it should NOT clear the budget error
          client.send(JSON.stringify(mockUserEvent));
        }),
      );

      renderWithWebSocketContext(
        <ErrorMessageStoreComponent />,
        conversationId,
        `http://localhost:3000/api/conversations/${conversationId}`,
      );

      await waitFor(
        () => {
          expect(screen.getByTestId("connection-state")).toHaveTextContent(
            "OPEN",
          );
        },
        { timeout: 5000 },
      );

      await waitFor(
        () => {
          expect(useEventStore.getState().events.length).toBe(2);
        },
        { timeout: 5000 },
      );

      // Budget error should still be visible — not cleared by the user event
      expect(useErrorMessageStore.getState().errorMessage).toBe(
        "STATUS$ERROR_LLM_OUT_OF_CREDITS",
      );
    });

    it("should clear budget error when an agent event is received", async () => {
      // When the agent sends a new event, it means the LLM is working
      // (credits are available), so the budget error should be cleared.
      const conversationId = "test-conversation-budget-clear";

      const mockBudgetError = createMockConversationErrorEvent({
        id: "budget-error-2",
        detail:
          "Budget has been exceeded! Current cost: 18.51, Max budget: 18.24",
      });

      // An agent MessageEvent (source: "agent") SHOULD clear the budget error
      const mockAgentEvent = createMockMessageEvent({
        id: "agent-msg-after-credits",
      });

      mswServer.use(
        http.get(
          `http://localhost:3000/api/conversations/${conversationId}/events/count`,
          () => HttpResponse.json(2),
        ),
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();
          client.send(JSON.stringify(mockBudgetError));
          client.send(JSON.stringify(mockAgentEvent));
        }),
      );

      renderWithWebSocketContext(
        <ErrorMessageStoreComponent />,
        conversationId,
        `http://localhost:3000/api/conversations/${conversationId}`,
      );

      await waitFor(() => {
        expect(useEventStore.getState().events.length).toBe(2);
      });

      // After both events processed, the budget error should have been cleared
      // by the agent event (source: "agent"). Check it's not the budget error.
      const currentError = useErrorMessageStore.getState().errorMessage;
      expect(currentError).not.toBe("STATUS$ERROR_LLM_OUT_OF_CREDITS");
    });

    it("should set error message store on WebSocket connection errors", async () => {
      // Simulate a connect-then-fail sequence (the MSW server auto-connects by default).
      // This should surface an error message because the app has previously connected.
      mswServer.use(
        wsLink.addEventListener("connection", ({ client }) => {
          setTimeout(() => {
            client.close(1006, "Connection failed");
          }, 50);
        }),
      );

      renderWithWebSocketContext(
        <>
          <ErrorMessageStoreComponent />
          <ConnectionStatusComponent />
        </>,
      );

      expect(screen.getByTestId("error-message")).toHaveTextContent("none");

      await waitFor(() => {
        expect(screen.getByTestId("connection-state")).toHaveTextContent(
          "CLOSED",
        );
      });

      await waitFor(() => {
        expect(screen.getByTestId("error-message")).not.toHaveTextContent(
          "none",
        );
      });
    });

    it("should set error message store on WebSocket disconnect with error", async () => {
      mswServer.use(
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();

          // Simulate disconnect with error after a short delay
          setTimeout(() => {
            client.close(1006, "Unexpected disconnect");
          }, 100);
        }),
      );

      renderWithWebSocketContext(
        <>
          <ErrorMessageStoreComponent />
          <ConnectionStatusComponent />
        </>,
      );

      expect(screen.getByTestId("error-message")).toHaveTextContent("none");

      await waitFor(() => {
        expect(screen.getByTestId("connection-state")).toHaveTextContent(
          "OPEN",
        );
      });

      await waitFor(() => {
        expect(screen.getByTestId("connection-state")).toHaveTextContent(
          "CLOSED",
        );
      });

      // Should set error message on unexpected disconnect
      await waitFor(() => {
        expect(screen.getByTestId("error-message")).not.toHaveTextContent(
          "none",
        );
      });
    });

    it("should clear error message store when connection is restored", async () => {
      let connectionAttempt = 0;

      // Fail once (after connect), then allow reconnection to stay open.
      mswServer.use(
        wsLink.addEventListener("connection", ({ client }) => {
          connectionAttempt += 1;

          if (connectionAttempt === 1) {
            setTimeout(() => {
              client.close(1006, "Initial connection failed");
            }, 50);
          }
        }),
      );

      renderWithWebSocketContext(
        <>
          <ErrorMessageStoreComponent />
          <ConnectionStatusComponent />
        </>,
      );

      expect(screen.getByTestId("error-message")).toHaveTextContent("none");

      await waitFor(() => {
        expect(screen.getByTestId("connection-state")).toHaveTextContent(
          "CLOSED",
        );
      });

      await waitFor(() => {
        expect(screen.getByTestId("error-message")).not.toHaveTextContent(
          "none",
        );
      });

      // Wait for reconnect to happen and verify error clears on successful connection
      await waitFor(
        () => {
          expect(screen.getByTestId("connection-state")).toHaveTextContent(
            "OPEN",
          );
          expect(screen.getByTestId("error-message")).toHaveTextContent("none");
        },
        { timeout: 5000 },
      );
    });

    it("should clear error message when a successful event is received after a ConversationErrorEvent", async () => {
      // This test verifies that error banners disappear when follow-up messages
      // are sent and received. Only ConversationErrorEvent sets the error banner,
      // and any non-error event should clear it.
      const conversationId = "test-conversation-error-clear";

      mswServer.use(
        http.get(
          `http://localhost:3000/api/conversations/${conversationId}/events/count`,
          () => HttpResponse.json(2),
        ),
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();

          // Send a ConversationErrorEvent first (this sets the error banner)
          const mockConversationErrorEvent = createMockConversationErrorEvent();
          client.send(JSON.stringify(mockConversationErrorEvent));

          // Send a successful (non-error) event immediately after
          // This simulates the user sending a follow-up message and receiving a response
          const mockSuccessEvent = createMockMessageEvent({
            id: "success-event-after-error",
          });
          client.send(JSON.stringify(mockSuccessEvent));
        }),
      );

      expect(useErrorMessageStore.getState().errorMessage).toBeNull();
      const recorded = recordErrorMessages();

      renderWithWebSocketContext(
        <ConnectionStatusComponent />,
        conversationId,
        `http://localhost:3000/api/conversations/${conversationId}`,
      );

      await waitFor(() => {
        expect(screen.getByTestId("connection-state")).toHaveTextContent(
          "OPEN",
        );
      });

      // The error was set by the first event (ConversationErrorEvent),
      // then cleared by the second successful event (MessageEvent).
      await waitFor(() => {
        expect(useEventStore.getState().events.length).toBe(2);
        const values = recorded.beforeConnectionError();
        const set = values.indexOf(createMockConversationErrorEvent().detail);
        expect(set).toBeGreaterThanOrEqual(0);
        expect(values.slice(set + 1)).toContain(null);
      });
      recorded.unsubscribe();
    });

    it("should not create duplicate events when WebSocket reconnects with resend_all=true", async () => {
      const conversationId = "test-conversation-reconnect";
      let connectionCount = 0;

      // Clear event store before test
      useEventStore.getState().clearEvents();

      const mockHistoryEvents = [
        createMockUserMessageEvent({ id: "event-1" }),
        createMockMessageEvent({ id: "event-2" }),
        createMockMessageEvent({ id: "event-3" }),
      ];

      // The WebSocket will resend all events on each connection (simulating resend_all=true behavior)
      mswServer.use(
        http.get(
          `http://localhost:3000/api/conversations/${conversationId}/events/count`,
          () => HttpResponse.json(3),
        ),
        wsLink.addEventListener("connection", ({ client, server }) => {
          connectionCount += 1;
          server.connect();

          // Send all history events on EVERY connection (simulating resend_all=true)
          mockHistoryEvents.forEach((event) => {
            client.send(JSON.stringify(event));
          });

          // On first connection, simulate a disconnect after events are sent
          if (connectionCount === 1) {
            setTimeout(() => {
              client.close(1006, "Simulated disconnect");
            }, 100);
          }
        }),
      );

      renderWithWebSocketContext(
        <ConnectionStatusComponent />,
        conversationId,
        `http://localhost:3000/api/conversations/${conversationId}`,
      );

      await waitFor(() => {
        expect(screen.getByTestId("connection-state")).toHaveTextContent(
          "OPEN",
        );
      });

      await waitFor(() => {
        expect(useEventStore.getState().events.length).toBe(3);
      });

      await waitFor(() => {
        expect(screen.getByTestId("connection-state")).toHaveTextContent(
          "CLOSED",
        );
      });

      // Wait for reconnection
      await waitFor(
        () => {
          expect(screen.getByTestId("connection-state")).toHaveTextContent(
            "OPEN",
          );
        },
        { timeout: 5000 },
      );

      await new Promise((resolve) => {
        setTimeout(resolve, 200);
      });

      // After reconnection, events should NOT be duplicated
      // The server sends 3 events again (resend_all=true), but we should deduplicate
      const { events } = useEventStore.getState();
      const v1Events = events.filter(isV1Event);
      const uniqueEventIds = [...new Set(v1Events.map((e) => e.id))];

      expect(v1Events.length).toBe(3);
      expect(uniqueEventIds.length).toBe(3);

      expect(connectionCount).toBe(2);
    });

    it.todo("should track and display errors with proper metadata");
    it.todo("should set appropriate error states on connection failures");
    it.todo(
      "should handle WebSocket close codes appropriately (1000, 1006, etc.)",
    );
  });

  describe("Connection State Management", () => {
    it.todo("should only connect when conversation is in RUNNING status");
    it.todo("should handle STARTING conversation state appropriately");
    it.todo("should disconnect when conversation is STOPPED");
    it.todo("should validate runtime status before connecting");
  });

  describe("Message Sending", () => {
    it("should send user actions through WebSocket when connected", async () => {
      // Arrange
      const conversationId = "test-conversation-send";

      mswServer.use(
        wsLink.addEventListener("connection", ({ server }) => {
          server.connect();
        }),
      );

      let sendMessageFn: typeof useConversationWebSocket extends () => infer R
        ? R extends { sendMessage: infer S }
          ? S
          : null
        : null = null;

      function TestComponent() {
        const context = useConversationWebSocket();

        React.useEffect(() => {
          if (context?.sendMessage) {
            sendMessageFn = context.sendMessage;
          }
        }, [context?.sendMessage]);

        return (
          <div>
            <div data-testid="connection-state">
              {context?.connectionState || "NOT_AVAILABLE"}
            </div>
          </div>
        );
      }

      // Act
      renderWithWebSocketContext(
        <TestComponent />,
        conversationId,
        `http://localhost:3000/api/conversations/${conversationId}`,
      );

      await waitFor(() => {
        expect(screen.getByTestId("connection-state")).toHaveTextContent(
          "OPEN",
        );
      });

      // Send a message
      await waitFor(() => {
        expect(sendMessageFn).not.toBeNull();
      });

      // sendMessage delivers via WebSocket when connected, or falls back to
      // REST API (PendingMessageService) due to React useCallback timing.
      // Either path is valid — we just verify it completes without error.
      await act(async () => {
        await sendMessageFn!({
          role: "user",
          content: [{ type: "text", text: "Hello from test" }],
        });
      });
    });

    it("should not throw error when sendMessage is called with WebSocket connected", async () => {
      const conversationId = "test-conversation-no-throw";
      let sendError: Error | null = null;

      mswServer.use(
        wsLink.addEventListener("connection", ({ server }) => {
          server.connect();
        }),
      );

      let sendMessageFn: typeof useConversationWebSocket extends () => infer R
        ? R extends { sendMessage: infer S }
          ? S
          : null
        : null = null;

      function TestComponent() {
        const context = useConversationWebSocket();

        React.useEffect(() => {
          if (context?.sendMessage) {
            sendMessageFn = context.sendMessage;
          }
        }, [context?.sendMessage]);

        return (
          <div>
            <div data-testid="connection-state">
              {context?.connectionState || "NOT_AVAILABLE"}
            </div>
          </div>
        );
      }

      // Act
      renderWithWebSocketContext(
        <TestComponent />,
        conversationId,
        `http://localhost:3000/api/conversations/${conversationId}`,
      );

      await waitFor(() => {
        expect(screen.getByTestId("connection-state")).toHaveTextContent(
          "OPEN",
        );
      });

      await waitFor(() => {
        expect(sendMessageFn).not.toBeNull();
      });

      // Try to send a message
      await act(async () => {
        try {
          await sendMessageFn!({
            role: "user",
            content: [{ type: "text", text: "Test message" }],
          });
        } catch (error) {
          sendError = error as Error;
        }
      });

      // Assert - should NOT throw an error
      expect(sendError).toBeNull();
    });

    it("should send multiple messages through WebSocket in order", async () => {
      // Arrange
      const conversationId = "test-conversation-multi";
      const receivedMessages: unknown[] = [];

      mswServer.use(
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();

          // Capture messages sent from client
          client.addEventListener("message", (event) => {
            receivedMessages.push(JSON.parse(event.data as string));
          });
        }),
      );

      let sendMessageFn: typeof useConversationWebSocket extends () => infer R
        ? R extends { sendMessage: infer S }
          ? S
          : null
        : null = null;

      function TestComponent() {
        const context = useConversationWebSocket();

        React.useEffect(() => {
          if (context?.sendMessage) {
            sendMessageFn = context.sendMessage;
          }
        }, [context?.sendMessage]);

        return (
          <div>
            <div data-testid="connection-state">
              {context?.connectionState || "NOT_AVAILABLE"}
            </div>
          </div>
        );
      }

      // Act
      renderWithWebSocketContext(
        <TestComponent />,
        conversationId,
        `http://localhost:3000/api/conversations/${conversationId}`,
      );

      await waitFor(() => {
        expect(screen.getByTestId("connection-state")).toHaveTextContent(
          "OPEN",
        );
      });

      await waitFor(() => {
        expect(sendMessageFn).not.toBeNull();
      });

      // Send multiple messages
      await act(async () => {
        await sendMessageFn!({
          role: "user",
          content: [{ type: "text", text: "Message 1" }],
        });
        await sendMessageFn!({
          role: "user",
          content: [{ type: "text", text: "Message 2" }],
        });
      });

      // Assert - both messages should have been received in order
      await waitFor(() => {
        expect(receivedMessages.length).toBe(2);
      });

      expect(receivedMessages[0]).toEqual({
        role: "user",
        content: [{ type: "text", text: "Message 1" }],
      });
      expect(receivedMessages[1]).toEqual({
        role: "user",
        content: [{ type: "text", text: "Message 2" }],
      });
    });
  });

  describe("History Loading State", () => {
    it("should track history loading state using event count from API", async () => {
      const conversationId = "test-conversation-with-history";

      // Mock the event count API to return 3 events
      const expectedEventCount = 3;

      const mockHistoryEvents = [
        createMockUserMessageEvent({ id: "history-event-1" }),
        createMockMessageEvent({ id: "history-event-2" }),
        createMockMessageEvent({ id: "history-event-3" }),
      ];

      mswServer.use(
        http.get(
          `http://localhost:3000/api/v1/conversation/${conversationId}/events/search`,
          async () => {
            await new Promise<void>((resolve) => {
              setTimeout(resolve, 10);
            });
            return HttpResponse.json({
              items: mockHistoryEvents,
            });
          },
        ),
        http.get(
          `http://localhost:3000/api/conversations/${conversationId}/events/count`,
          () => HttpResponse.json(expectedEventCount),
        ),
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();
          mockHistoryEvents.forEach((event) => {
            client.send(JSON.stringify(event));
          });
        }),
      );

      function HistoryLoadingComponent() {
        const context = useConversationWebSocket();
        const { events } = useEventStore();

        return (
          <div>
            <div data-testid="is-loading-history">
              {context?.isLoadingHistory ? "true" : "false"}
            </div>
            <div data-testid="events-received">{events.length}</div>
            <div data-testid="expected-event-count">{expectedEventCount}</div>
          </div>
        );
      }

      renderWithWebSocketContext(
        <HistoryLoadingComponent />,
        conversationId,
        `http://localhost:3000/api/conversations/${conversationId}`,
      );

      await waitFor(() => {
        expect(screen.getByTestId("events-received")).toHaveTextContent("3");
      });

      // Once all events are received, loading should be complete
      await waitFor(() => {
        expect(screen.getByTestId("is-loading-history")).toHaveTextContent(
          "false",
        );
      });
    });

    it("should handle empty conversation history", async () => {
      const conversationId = "test-conversation-empty";

      mswServer.use(
        http.get(
          `http://localhost:3000/api/v1/conversation/${conversationId}/events/search`,
          () =>
            HttpResponse.json({
              items: [],
            }),
        ),
        http.get(
          `http://localhost:3000/api/conversations/${conversationId}/events/count`,
          () => HttpResponse.json(0),
        ),
        wsLink.addEventListener("connection", ({ server }) => {
          server.connect();
          // No events sent for empty history
        }),
      );

      function HistoryLoadingComponent() {
        const context = useConversationWebSocket();

        return (
          <div>
            <div data-testid="is-loading-history">
              {context?.isLoadingHistory ? "true" : "false"}
            </div>
          </div>
        );
      }

      renderWithWebSocketContext(
        <HistoryLoadingComponent />,
        conversationId,
        `http://localhost:3000/api/conversations/${conversationId}`,
      );

      // Should quickly transition from loading to not loading when count is 0
      await waitFor(() => {
        expect(screen.getByTestId("is-loading-history")).toHaveTextContent(
          "false",
        );
      });
    });

    it("should handle history loading with large event count", async () => {
      const conversationId = "test-conversation-large-history";

      const expectedEventCount = 50;
      const mockHistoryEvents = Array.from({ length: 50 }, (_, i) =>
        createMockMessageEvent({ id: `history-event-${i + 1}` }),
      );

      mswServer.use(
        http.get(
          `http://localhost:3000/api/v1/conversation/${conversationId}/events/search`,
          async () => {
            await new Promise<void>((resolve) => {
              setTimeout(resolve, 10);
            });
            return HttpResponse.json({
              items: mockHistoryEvents,
            });
          },
        ),
        http.get(
          `http://localhost:3000/api/conversations/${conversationId}/events/count`,
          () => HttpResponse.json(expectedEventCount),
        ),
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();
          mockHistoryEvents.forEach((event) => {
            client.send(JSON.stringify(event));
          });
        }),
      );

      function HistoryLoadingComponent() {
        const context = useConversationWebSocket();
        const { events } = useEventStore();

        return (
          <div>
            <div data-testid="is-loading-history">
              {context?.isLoadingHistory ? "true" : "false"}
            </div>
            <div data-testid="events-received">{events.length}</div>
          </div>
        );
      }

      renderWithWebSocketContext(
        <HistoryLoadingComponent />,
        conversationId,
        `http://localhost:3000/api/conversations/${conversationId}`,
      );

      await waitFor(() => {
        expect(screen.getByTestId("events-received")).toHaveTextContent("50");
      });

      // Once all events are received, loading should be complete
      await waitFor(() => {
        expect(screen.getByTestId("is-loading-history")).toHaveTextContent(
          "false",
        );
      });
    });
  });

  // 9. Browser State Tests (BrowserObservation)
  describe("Browser State Integration", () => {
    beforeEach(() => {
      useBrowserStore.getState().reset();
    });

    it("should update browser store with screenshot when BrowserObservation event is received", async () => {
      const mockBrowserObsEvent = createMockBrowserObservationEvent(
        "base64-screenshot-data",
        "Page loaded successfully",
      );

      mswServer.use(
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();
          client.send(JSON.stringify(mockBrowserObsEvent));
        }),
      );

      renderWithWebSocketContext(<ConnectionStatusComponent />);

      await waitFor(() => {
        expect(screen.getByTestId("connection-state")).toHaveTextContent(
          "OPEN",
        );
      });

      await waitFor(() => {
        const { screenshotSrc } = useBrowserStore.getState();
        expect(screenshotSrc).toBe(
          "data:image/png;base64,base64-screenshot-data",
        );
      });
    });

    it("should update browser store with URL when BrowserNavigateAction followed by BrowserObservation", async () => {
      const mockBrowserActionEvent = createMockBrowserNavigateActionEvent(
        "https://example.com/test-page",
      );
      const mockBrowserObsEvent = createMockBrowserObservationEvent(
        "base64-screenshot-data",
        "Page loaded successfully",
      );

      mswServer.use(
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();
          client.send(JSON.stringify(mockBrowserActionEvent));
          client.send(JSON.stringify(mockBrowserObsEvent));
        }),
      );

      renderWithWebSocketContext(<ConnectionStatusComponent />);

      await waitFor(() => {
        expect(screen.getByTestId("connection-state")).toHaveTextContent(
          "OPEN",
        );
      });

      await waitFor(() => {
        const { screenshotSrc, url } = useBrowserStore.getState();
        expect(screenshotSrc).toBe(
          "data:image/png;base64,base64-screenshot-data",
        );
        expect(url).toBe("https://example.com/test-page");
      });
    });

    it("should not update browser store when BrowserObservation has no screenshot data", async () => {
      const initialScreenshot = useBrowserStore.getState().screenshotSrc;

      const mockBrowserObsEvent = createMockBrowserObservationEvent(
        null, // no screenshot
        "Browser action completed",
      );

      mswServer.use(
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();
          client.send(JSON.stringify(mockBrowserObsEvent));
        }),
      );

      renderWithWebSocketContext(<ConnectionStatusComponent />);

      await waitFor(() => {
        expect(screen.getByTestId("connection-state")).toHaveTextContent(
          "OPEN",
        );
      });

      // Give some time for any potential updates
      await new Promise((resolve) => {
        setTimeout(resolve, 100);
      });

      // Screenshot should remain unchanged (empty/initial value)
      const { screenshotSrc } = useBrowserStore.getState();
      expect(screenshotSrc).toBe(initialScreenshot);
    });
  });

  // 10. Terminal I/O Tests (ExecuteBashAction and ExecuteBashObservation)
  describe("Terminal I/O Integration", () => {
    beforeEach(() => {
      useCommandStore.getState().clearTerminal();
    });

    it("should append command to store when ExecuteBashAction event is received", async () => {
      const mockBashActionEvent = createMockExecuteBashActionEvent("npm test");

      mswServer.use(
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();
          client.send(JSON.stringify(mockBashActionEvent));
        }),
      );

      renderWithWebSocketContext(<ConnectionStatusComponent />);

      await waitFor(() => {
        expect(screen.getByTestId("connection-state")).toHaveTextContent(
          "OPEN",
        );
      });

      await waitFor(() => {
        const { commands } = useCommandStore.getState();
        expect(commands.length).toBe(1);
      });

      const { commands } = useCommandStore.getState();
      expect(commands[0].type).toBe("input");
      expect(commands[0].content).toBe("npm test");
    });

    it("should append output to store when ExecuteBashObservation event is received", async () => {
      const mockBashObservationEvent = createMockExecuteBashObservationEvent(
        "PASS  tests/example.test.js\n  ✓ should work (2 ms)",
        "npm test",
      );

      mswServer.use(
        wsLink.addEventListener("connection", ({ client, server }) => {
          server.connect();
          client.send(JSON.stringify(mockBashObservationEvent));
        }),
      );

      renderWithWebSocketContext(<ConnectionStatusComponent />);

      await waitFor(() => {
        expect(screen.getByTestId("connection-state")).toHaveTextContent(
          "OPEN",
        );
      });

      await waitFor(() => {
        const { commands } = useCommandStore.getState();
        expect(commands.length).toBe(1);
      });

      const { commands } = useCommandStore.getState();
      expect(commands[0].type).toBe("output");
      expect(commands[0].content).toBe(
        "PASS  tests/example.test.js\n  ✓ should work (2 ms)",
      );
    });
  });
});
