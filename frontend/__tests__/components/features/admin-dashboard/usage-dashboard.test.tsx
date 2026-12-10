import { screen, waitFor } from "@testing-library/react";
import { createRoutesStub } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { renderWithProviders } from "test-utils";
import { organizationService } from "#/api/organization-service/organization-service.api";
import { UsageDashboard } from "#/components/features/admin-dashboard/usage-dashboard";
import { useSelectedOrganizationStore } from "#/stores/selected-organization-store";

describe("UsageDashboard Conversations tab", () => {
  beforeEach(() => {
    useSelectedOrganizationStore.setState({ organizationId: "org-1" });
    vi.spyOn(organizationService, "getConversationStats").mockResolvedValue(
      // Only the fields the dashboard reads.
      { active_conversations: 0 } as never,
    );
    vi.spyOn(organizationService, "getUsageStats").mockResolvedValue(
      {} as never,
    );
    vi.spyOn(organizationService, "getUserUsageStats").mockResolvedValue({
      items: [],
    } as never);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    useSelectedOrganizationStore.setState({ organizationId: null });
  });

  // Defaulting to "running" hid every idle, finished, or errored conversation.
  it("lists conversations of every status by default", async () => {
    const getConversations = vi
      .spyOn(organizationService, "getConversations")
      .mockResolvedValue({
        items: [],
        total_items: 0,
        total_pages: 0,
      } as never);
    const RouterStub = createRoutesStub([
      { path: "/", Component: UsageDashboard },
    ]);

    renderWithProviders(<RouterStub initialEntries={["/"]} />);

    await screen.findByRole("button", { name: /conversations/i });
    await waitFor(() => expect(getConversations).toHaveBeenCalled());
    expect(getConversations).toHaveBeenLastCalledWith(
      expect.objectContaining({ executionStatus: undefined }),
    );
  });
});
