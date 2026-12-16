import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { LlmProfileSummary } from "#/api/settings-service/profiles-service.api";
import { OrgDeleteProfileModal } from "#/components/features/settings/org-delete-profile-modal";
import { useAgentProfiles } from "#/hooks/query/use-agent-profiles";
import { server } from "#/mocks/node";
import { createMockWebClientConfig } from "#/mocks/settings-handlers";
import { queryClient } from "#/query-client-config";
import { displayErrorToast } from "#/utils/custom-toast-handlers";

vi.mock("#/utils/custom-toast-handlers");

const DELETE_URL = "/api/organizations/:orgId/profiles/:name";

const profile: LlmProfileSummary = {
  name: "retired",
  model: "provider/model",
  base_url: null,
  api_key_set: true,
};

// Stands in for a page that keeps the agent profiles loaded.
function AgentProfilesList() {
  useAgentProfiles();
  return null;
}

// The app's own query client, so its global error handling takes part.
function renderModal(children?: React.ReactNode) {
  render(
    <QueryClientProvider client={queryClient}>
      {children}
      <OrgDeleteProfileModal
        orgId="org-1"
        profile={profile}
        onClose={vi.fn()}
      />
    </QueryClientProvider>,
  );
}

afterEach(() => {
  queryClient.clear();
  vi.clearAllMocks();
});

describe("OrgDeleteProfileModal", () => {
  it("warns that personal agent profiles move to the default LLM profile", () => {
    // Arrange & Act
    renderModal();

    // Assert
    expect(
      screen.getByText("SETTINGS$ORG_LLM_PROFILE_DELETE_WARNING"),
    ).toBeInTheDocument();
  });

  it("shows the server's reason once when the delete is refused", async () => {
    // Arrange
    const reason = "Set another LLM profile as the default first.";
    server.use(
      http.delete(DELETE_URL, () =>
        HttpResponse.json({ detail: reason }, { status: 409 }),
      ),
    );
    renderModal();

    // Act
    await userEvent.click(screen.getByTestId("delete-profile-confirm"));

    // Assert
    await waitFor(() => expect(displayErrorToast).toHaveBeenCalled());
    expect(vi.mocked(displayErrorToast).mock.calls).toEqual([[reason]]);
  });

  it("reloads the agent profiles after the delete", async () => {
    // Arrange
    const listAgentProfiles = vi.fn(() =>
      HttpResponse.json({ profiles: [], active_agent_profile_id: null }),
    );
    server.use(
      http.get("/api/v1/web-client/config", () =>
        HttpResponse.json(createMockWebClientConfig()),
      ),
      http.get("/api/agent-profiles", listAgentProfiles),
      http.delete(DELETE_URL, () => new HttpResponse(null, { status: 204 })),
    );
    renderModal(<AgentProfilesList />);
    await waitFor(() => expect(listAgentProfiles).toHaveBeenCalledTimes(1));

    // Act
    await userEvent.click(screen.getByTestId("delete-profile-confirm"));

    // Assert
    await waitFor(() => expect(listAgentProfiles).toHaveBeenCalledTimes(2));
  });
});
