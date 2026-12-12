import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { describe, expect, it, vi } from "vitest";
import { SettingsLayout } from "#/components/features/settings/settings-layout";

vi.mock("#/components/features/settings/settings-desktop-sidebar", () => ({
  SettingsDesktopSidebar: () => <aside />,
}));

vi.mock("#/components/features/settings/settings-mobile-drawer", () => ({
  SettingsMobileDrawer: () => null,
}));

vi.mock("#/components/features/settings/mobile-header", () => ({
  MobileHeader: () => null,
}));

const renderLayout = (wideContent?: boolean) =>
  render(
    <MemoryRouter>
      <SettingsLayout navigationItems={[]} wideContent={wideContent}>
        <div data-testid="page" />
      </SettingsLayout>
    </MemoryRouter>,
  );

describe("SettingsLayout", () => {
  it("caps page content at 800px by default", () => {
    renderLayout();

    expect(screen.getByTestId("page").parentElement).toHaveClass(
      "max-w-[800px]",
    );
  });

  it("lets wide pages use the full content width", () => {
    renderLayout(true);

    const content = screen.getByTestId("page").parentElement;
    expect(content).toHaveClass("max-w-none");
    expect(content).not.toHaveClass("max-w-[800px]");
  });
});
