import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { GitLabRelayOrgTargets } from "#/components/features/super-admin/instance-gitlab-relay-setting";

const ORGS = [
  { id: "org-a", name: "Alpha" },
  { id: "org-b", name: "Beta" },
];

function renderTargets(
  props: Partial<Parameters<typeof GitLabRelayOrgTargets>[0]> = {},
) {
  const onInclude = vi.fn();
  const onExclude = vi.fn();
  render(
    <GitLabRelayOrgTargets
      organizations={ORGS}
      includedOrgIds={[]}
      pending={false}
      onInclude={onInclude}
      onExclude={onExclude}
      {...props}
    />,
  );
  return { onInclude, onExclude };
}

describe("GitLabRelayOrgTargets", () => {
  it("adds only the chosen organization", async () => {
    const user = userEvent.setup();
    const { onInclude, onExclude } = renderTargets({
      includedOrgIds: ["org-b"],
    });

    await user.selectOptions(
      screen.getByTestId("gitlab-relay-org-select"),
      "org-a",
    );
    await user.click(screen.getByTestId("gitlab-relay-add-org"));

    expect(onInclude).toHaveBeenCalledTimes(1);
    expect(onInclude).toHaveBeenCalledWith("org-a");
    expect(onExclude).not.toHaveBeenCalled();
  });

  it("removes only the chosen organization", async () => {
    const user = userEvent.setup();
    const { onInclude, onExclude } = renderTargets({
      includedOrgIds: ["org-a", "org-b"],
    });

    await user.click(screen.getByTestId("gitlab-relay-remove-org-a"));

    expect(onExclude).toHaveBeenCalledTimes(1);
    expect(onExclude).toHaveBeenCalledWith("org-a");
    expect(onInclude).not.toHaveBeenCalled();
  });

  it("does not offer an organization that is already listed", () => {
    renderTargets({ includedOrgIds: ["org-a"] });

    expect(screen.queryByRole("option", { name: "Alpha" })).toBeNull();
    expect(screen.getByRole("option", { name: "Beta" })).toBeInTheDocument();
  });

  it("allows no edit while one is pending", () => {
    renderTargets({ pending: true, includedOrgIds: ["org-a"] });

    expect(screen.getByTestId("gitlab-relay-org-select")).toBeDisabled();
    expect(screen.getByTestId("gitlab-relay-remove-org-a")).toBeDisabled();
  });
});
