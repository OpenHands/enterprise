import { screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { createRoutesStub } from "react-router";
import React from "react";
import { renderWithProviders } from "test-utils";
import { ConversationPanel } from "#/components/features/conversation-panel/conversation-panel";
import V1ConversationService from "#/api/conversation-service/v1-conversation-service.api";
import { V1AppConversation } from "#/api/conversation-service/v1-conversation-service.types";
import { V1SandboxStatus } from "#/api/sandbox-service/sandbox-service.types";
import { V1ExecutionStatus } from "#/types/v1/core";
import { useSelectedOrganizationStore } from "#/stores/selected-organization-store";

const mockStopConversationMutate = vi.fn();
vi.mock("#/hooks/mutation/use-unified-stop-conversation", () => ({
  useUnifiedPauseConversationSandbox: () => ({
    mutate: mockStopConversationMutate,
  }),
}));

// The list share entry mirrors the in-conversation toggle, which is offered
// only on a SaaS backend. The mock API reports OSS by default.
const mockState = vi.hoisted(() => ({
  appMode: "saas",
  organizations: [] as { id: string; name: string; is_personal?: boolean }[],
}));
vi.mock("#/hooks/query/use-config", () => ({
  useConfig: () => ({ data: { app_mode: mockState.appMode } }),
}));

// Keep the test hermetic: the panel's org lookup decides whether the entry is
// offered, so it is driven directly instead of through the mock API.
vi.mock("#/hooks/query/use-organizations", () => ({
  useOrganizations: () => ({
    data: { organizations: mockState.organizations, currentOrgId: null },
  }),
}));

// Disable the sidebar start-tasks lookup: it is unrelated to this change and
// would otherwise issue a request that can outlive the test.
vi.mock("#/hooks/query/use-settings", () => ({
  useSettings: () => ({ data: { v1_enabled: false } }),
}));

vi.mock("#/utils/custom-toast-handlers", () => ({
  displaySuccessToast: vi.fn(),
  displayErrorToast: vi.fn(),
  TOAST_OPTIONS: {},
}));

// "2" (Acme Corp) is a team org; "1" is a personal workspace, whose id is the
// user's own id.
const TEAM_ORG = { id: "2", name: "Acme Corp", is_personal: false };
const PERSONAL_ORG = { id: "1", name: "Personal Workspace", is_personal: true };
const TEAM_ORG_ID = TEAM_ORG.id;
const PERSONAL_ORG_ID = PERSONAL_ORG.id;

const createMockConversation = (
  overrides: Partial<V1AppConversation> = {},
): V1AppConversation => ({
  id: "test-id",
  title: "Test Conversation",
  selected_repository: null,
  git_provider: null,
  selected_branch: null,
  updated_at: "2021-10-01T12:00:00Z",
  created_at: "2021-10-01T12:00:00Z",
  sandbox_status: "STOPPED" as V1SandboxStatus,
  execution_status: V1ExecutionStatus.FINISHED,
  conversation_url: null,
  created_by_user_id: "user1",
  metrics: null,
  llm_model: null,
  sandbox_id: "sandbox1",
  trigger: null,
  pr_number: [],
  session_api_key: null,
  sub_conversation_ids: [],
  ...overrides,
});

describe("ConversationPanel share with org", () => {
  const onCloseMock = vi.fn();
  const RouterStub = createRoutesStub([
    {
      Component: () => <ConversationPanel onClose={onCloseMock} />,
      path: "/",
    },
    {
      Component: () => null,
      path: "/conversations/:conversationId",
    },
  ]);

  const renderPanel = () => renderWithProviders(<RouterStub />);

  const openRowMenu = async (user: ReturnType<typeof userEvent.setup>) => {
    const card = await screen.findByTestId("conversation-card");
    await user.click(within(card).getByTestId("ellipsis-button"));
    return card;
  };

  beforeEach(() => {
    vi.clearAllMocks();
    mockState.appMode = "saas";
    mockState.organizations = [TEAM_ORG];
    useSelectedOrganizationStore.setState({ organizationId: TEAM_ORG_ID });
    vi.spyOn(V1ConversationService, "searchConversations").mockResolvedValue({
      items: [createMockConversation({ id: "1", title: "Conversation 1" })],
      next_page_id: null,
    });
  });

  it("offers sharing and shares the conversation with the org", async () => {
    const user = userEvent.setup();
    const updateSpy = vi
      .spyOn(V1ConversationService, "updateConversationPublicFlag")
      .mockResolvedValue(createMockConversation({ id: "1", public: true }));
    renderPanel();

    const card = await openRowMenu(user);
    const entry = await within(card).findByTestId("share-publicly-button");
    expect(within(entry).getByRole("checkbox")).not.toBeChecked();

    await user.click(entry);

    await waitFor(() => expect(updateSpy).toHaveBeenCalledWith("1", true));
  });

  it("offers the entry checked and stops sharing a shared conversation", async () => {
    const user = userEvent.setup();
    vi.spyOn(V1ConversationService, "searchConversations").mockResolvedValue({
      items: [
        createMockConversation({
          id: "1",
          title: "Conversation 1",
          public: true,
        }),
      ],
      next_page_id: null,
    });
    const updateSpy = vi
      .spyOn(V1ConversationService, "updateConversationPublicFlag")
      .mockResolvedValue(createMockConversation({ id: "1", public: false }));
    renderPanel();

    const card = await openRowMenu(user);
    const entry = await within(card).findByTestId("share-publicly-button");
    expect(within(entry).getByRole("checkbox")).toBeChecked();

    await user.click(entry);

    await waitFor(() => expect(updateSpy).toHaveBeenCalledWith("1", false));
  });

  it("does not offer sharing in a personal workspace", async () => {
    const user = userEvent.setup();
    mockState.organizations = [PERSONAL_ORG];
    useSelectedOrganizationStore.setState({
      organizationId: PERSONAL_ORG_ID,
    });
    renderPanel();

    const card = await openRowMenu(user);
    expect(within(card).getByTestId("delete-button")).toBeInTheDocument();
    expect(
      within(card).queryByTestId("share-publicly-button"),
    ).not.toBeInTheDocument();
  });

  it("does not offer sharing on an OSS backend", async () => {
    const user = userEvent.setup();
    mockState.appMode = "oss";
    renderPanel();

    const card = await openRowMenu(user);
    expect(within(card).getByTestId("delete-button")).toBeInTheDocument();
    expect(
      within(card).queryByTestId("share-publicly-button"),
    ).not.toBeInTheDocument();
  });
});
