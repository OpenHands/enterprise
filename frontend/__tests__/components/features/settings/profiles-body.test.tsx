import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { LlmProfileSummary } from "#/api/settings-service/profiles-service.api";
import { ProfilesBody } from "#/components/features/settings/profiles-body";

const profiles: LlmProfileSummary[] = [
  { name: "p1", model: "openai/gpt-4o", base_url: null, api_key_set: true },
  { name: "p2", model: "anthropic/claude", base_url: null, api_key_set: true },
];

const linkedProfiles: LlmProfileSummary[] = [
  {
    name: "p1",
    model: "openai/gpt-4o",
    base_url: null,
    api_key_set: true,
    provider_connection_id: "conn-1",
  },
  {
    name: "p2",
    model: "openai/o3",
    base_url: null,
    api_key_set: true,
    provider_connection_id: "conn-1",
  },
  {
    name: "p3",
    model: "anthropic/claude",
    base_url: null,
    api_key_set: true,
    provider_connection_id: "conn-2",
  },
  { name: "p4", model: "openhands/sonnet", base_url: null, api_key_set: true },
];

describe("ProfilesBody", () => {
  it("announces loading while profiles are unavailable", () => {
    render(
      <ProfilesBody
        isLoading
        loadError={null}
        profiles={[]}
        active={null}
        onActivate={vi.fn()}
        onEdit={vi.fn()}
        onRename={vi.fn()}
        onDelete={vi.fn()}
        isActivating={false}
      />,
    );

    expect(
      screen.getByRole("status", { name: "HOME$LOADING" }),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("loading-spinner")).not.toBeInTheDocument();
  });

  it("shows the load-error paragraph when loadError is set", () => {
    render(
      <ProfilesBody
        isLoading={false}
        loadError={new Error("boom")}
        profiles={[]}
        active={null}
        onActivate={vi.fn()}
        onEdit={vi.fn()}
        onRename={vi.fn()}
        onDelete={vi.fn()}
        isActivating={false}
      />,
    );

    expect(
      screen.getByText("SETTINGS$PROFILES_LOAD_ERROR"),
    ).toBeInTheDocument();
  });

  it("shows the empty-state paragraph when no profiles are passed", () => {
    render(
      <ProfilesBody
        isLoading={false}
        loadError={null}
        profiles={[]}
        active={null}
        onActivate={vi.fn()}
        onEdit={vi.fn()}
        onRename={vi.fn()}
        onDelete={vi.fn()}
        isActivating={false}
      />,
    );

    expect(screen.getByText("SETTINGS$PROFILES_EMPTY")).toBeInTheDocument();
  });

  it.each([
    [true, "SETTINGS$NO_DEFAULT_MODEL_ADMIN_HINT"],
    [false, "SETTINGS$NO_DEFAULT_MODEL_MEMBER_HINT"],
  ])(
    "says no default model is configured (canManage=%s)",
    (canManage, hint) => {
      render(
        <ProfilesBody
          isLoading={false}
          loadError={null}
          profiles={[]}
          active={null}
          onActivate={vi.fn()}
          onEdit={vi.fn()}
          onRename={vi.fn()}
          onDelete={vi.fn()}
          isActivating={false}
          canManage={canManage}
          noDefaultModel
        />,
      );

      expect(
        screen.getByText("SETTINGS$NO_DEFAULT_MODEL_CONFIGURED"),
      ).toBeInTheDocument();
      expect(screen.getByText(hint)).toBeInTheDocument();
      expect(screen.queryByText("SETTINGS$PROFILES_EMPTY")).toBeNull();
    },
  );

  it("lists saved profiles even when no default model is configured", () => {
    render(
      <ProfilesBody
        isLoading={false}
        loadError={null}
        profiles={profiles}
        active="p1"
        onActivate={vi.fn()}
        onEdit={vi.fn()}
        onRename={vi.fn()}
        onDelete={vi.fn()}
        isActivating={false}
        noDefaultModel
      />,
    );

    expect(screen.queryByTestId("no-default-model")).toBeNull();
    expect(screen.getByText("p1")).toBeInTheDocument();
  });

  it("renders one ProfileRow per profile and marks the active one", () => {
    render(
      <ProfilesBody
        isLoading={false}
        loadError={null}
        profiles={profiles}
        active="p1"
        onActivate={vi.fn()}
        onEdit={vi.fn()}
        onRename={vi.fn()}
        onDelete={vi.fn()}
        isActivating={false}
      />,
    );

    const rows = screen.getAllByTestId("profile-row");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("p1");
    expect(rows[0]).toHaveTextContent("SETTINGS$PROFILE_ACTIVE_BADGE");
    expect(rows[1]).not.toHaveTextContent("SETTINGS$PROFILE_ACTIVE_BADGE");
  });

  it("renders profiles without action menus when management is disabled", () => {
    render(
      <ProfilesBody
        isLoading={false}
        loadError={null}
        profiles={profiles}
        active="p1"
        onActivate={vi.fn()}
        onEdit={vi.fn()}
        onRename={vi.fn()}
        onDelete={vi.fn()}
        isActivating={false}
        canManage={false}
      />,
    );

    expect(screen.getAllByTestId("profile-row")).toHaveLength(2);
    expect(
      screen.queryByTestId("profile-menu-trigger"),
    ).not.toBeInTheDocument();
  });

  it("renders a flat list when no profile links to a connection", () => {
    render(
      <ProfilesBody
        isLoading={false}
        loadError={null}
        profiles={profiles}
        active="p1"
        connectionNamesById={{ "conn-1": "Anthropic key" }}
        onActivate={vi.fn()}
        onEdit={vi.fn()}
        onRename={vi.fn()}
        onDelete={vi.fn()}
        isActivating={false}
      />,
    );

    expect(screen.getAllByTestId("profile-row")).toHaveLength(2);
    expect(
      screen.queryByTestId("profile-group-header"),
    ).not.toBeInTheDocument();
  });

  it("groups linked profiles under their connection's display name", () => {
    render(
      <ProfilesBody
        isLoading={false}
        loadError={null}
        profiles={linkedProfiles}
        active="p1"
        connectionNamesById={{
          "conn-1": "OpenAI key",
          "conn-2": "Anthropic key",
        }}
        onActivate={vi.fn()}
        onEdit={vi.fn()}
        onRename={vi.fn()}
        onDelete={vi.fn()}
        isActivating={false}
      />,
    );

    const headers = screen.getAllByTestId("profile-group-header");
    expect(headers).toHaveLength(3);
    expect(headers[0]).toHaveTextContent("OpenAI key");
    expect(headers[1]).toHaveTextContent("Anthropic key");
    expect(headers[2]).toHaveTextContent("SETTINGS$PROFILES_UNGROUPED");

    const rows = screen.getAllByTestId("profile-row");
    expect(rows).toHaveLength(4);
    // Group order: conn-1 (p1, p2), conn-2 (p3), unlinked (p4).
    expect(rows[0]).toHaveTextContent("p1");
    expect(rows[1]).toHaveTextContent("p2");
    expect(rows[2]).toHaveTextContent("p3");
    expect(rows[3]).toHaveTextContent("p4");
  });

  it("keeps the flat list while no connection name is known", () => {
    // The personal list never supplies names, and the org list has none
    // until the connections query resolves; neither may show a raw id.
    render(
      <ProfilesBody
        isLoading={false}
        loadError={null}
        profiles={[linkedProfiles[0]]}
        active="p1"
        connectionNamesById={{}}
        onActivate={vi.fn()}
        onEdit={vi.fn()}
        onRename={vi.fn()}
        onDelete={vi.fn()}
        isActivating={false}
      />,
    );

    expect(screen.getAllByTestId("profile-row")).toHaveLength(1);
    expect(
      screen.queryByTestId("profile-group-header"),
    ).not.toBeInTheDocument();
  });

  it("labels a group whose connection name is unknown neutrally", () => {
    render(
      <ProfilesBody
        isLoading={false}
        loadError={null}
        profiles={[linkedProfiles[0], linkedProfiles[2]]}
        active="p1"
        connectionNamesById={{ "conn-1": "OpenAI key" }}
        onActivate={vi.fn()}
        onEdit={vi.fn()}
        onRename={vi.fn()}
        onDelete={vi.fn()}
        isActivating={false}
      />,
    );

    const headers = screen.getAllByTestId("profile-group-header");
    expect(headers).toHaveLength(2);
    expect(headers[0]).toHaveTextContent("OpenAI key");
    expect(headers[1]).toHaveTextContent(
      "SETTINGS$PROVIDER_CONNECTION_UNKNOWN",
    );
    expect(headers[1]).not.toHaveTextContent("conn-2");
  });
});
