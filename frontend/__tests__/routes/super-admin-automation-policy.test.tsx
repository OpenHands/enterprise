import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { expect, it, vi } from "vitest";
import translations from "#/i18n/translation.json";
import { server } from "#/mocks/node";
import SuperAdminAutomationPolicyRoute from "#/routes/super-admin-automation-policy";

vi.mock("react-i18next", async (importOriginal) => ({
  ...(await importOriginal<typeof import("react-i18next")>()),
  useTranslation: () => ({
    t: (key: keyof typeof translations, options?: { seconds: number }) => {
      const text = translations[key].en;
      return options
        ? text.replace("{{seconds}}", String(options.seconds))
        : text;
    },
  }),
}));

const settingsPath = "/api/admin/operational-settings";

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <SuperAdminAutomationPolicyRoute />
    </QueryClientProvider>,
  );
}

it("shows inherited deployment values and saves a cleared override as null", async () => {
  let settings: {
    max_run_duration: number | null;
    default_run_duration: null;
  } = {
    max_run_duration: 900,
    default_run_duration: null,
  };
  const onSave = vi.fn();
  server.use(
    http.get(settingsPath, () => HttpResponse.json(settings)),
    http.patch(settingsPath, async ({ request }) => {
      const changes = (await request.json()) as Partial<typeof settings>;
      onSave(changes);
      settings = { ...settings, ...changes };
      return HttpResponse.json(settings);
    }),
    http.get("/api/admin/automation-deployment-timeouts", () =>
      HttpResponse.json({ max_run_duration: 1500, default_run_duration: 420 }),
    ),
  );

  renderPage();

  const inheritedDefault =
    await screen.findByPlaceholderText("Inherited (420 s)");
  expect(inheritedDefault).toHaveValue(null);
  const maximum = screen.getByRole("spinbutton", {
    name: "Maximum run time (seconds)",
  });
  expect(maximum).toHaveValue(900);
  const save = screen.getByRole("button", { name: "Save Changes" });
  expect(save).toBeDisabled();

  const user = userEvent.setup();
  await user.clear(maximum);
  await user.click(save);

  await waitFor(() =>
    expect(onSave).toHaveBeenCalledExactlyOnceWith({ max_run_duration: null }),
  );
  expect(maximum).toHaveValue(null);
  expect(maximum).toHaveAttribute("placeholder", "Inherited (1500 s)");
  await waitFor(() => expect(save).toBeDisabled());
});

it("caps the inherited default at the saved or edited maximum", async () => {
  server.use(
    http.get(settingsPath, () =>
      HttpResponse.json({ max_run_duration: 900, default_run_duration: null }),
    ),
    http.get("/api/admin/automation-deployment-timeouts", () =>
      HttpResponse.json({ max_run_duration: 1500, default_run_duration: 1200 }),
    ),
  );

  renderPage();

  const inheritedDefault =
    await screen.findByPlaceholderText("Inherited (900 s)");
  expect(inheritedDefault).toHaveValue(null);
  const maximum = screen.getByRole("spinbutton", {
    name: "Maximum run time (seconds)",
  });
  const user = userEvent.setup();
  await user.clear(maximum);
  expect(inheritedDefault).toHaveAttribute("placeholder", "Inherited (1200 s)");
  await user.type(maximum, "800");
  expect(inheritedDefault).toHaveAttribute("placeholder", "Inherited (800 s)");
  await user.clear(maximum);
  await user.type(maximum, "2000");
  expect(inheritedDefault).toHaveAttribute("placeholder", "Inherited (1200 s)");
});

it("keeps the settings editable when the deployment values are unavailable", async () => {
  server.use(
    http.get(settingsPath, () =>
      HttpResponse.json({ max_run_duration: null, default_run_duration: null }),
    ),
    http.get("/api/admin/automation-deployment-timeouts", () =>
      HttpResponse.json(null),
    ),
  );

  renderPage();

  const maximum = await screen.findByRole("spinbutton", {
    name: "Maximum run time (seconds)",
  });
  expect(maximum).toHaveValue(null);
  expect(maximum).toBeEnabled();
});
