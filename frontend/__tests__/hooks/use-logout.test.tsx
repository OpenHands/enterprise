import React from "react";
import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  QueryClient,
  QueryClientProvider,
  isCancelledError,
} from "@tanstack/react-query";
import { useLogout } from "#/hooks/mutation/use-logout";
import AuthService from "#/api/auth-service/auth-service.api";
import { clearLoginData } from "#/utils/local-storage";

vi.mock("#/api/auth-service/auth-service.api");
vi.mock("#/utils/local-storage");
const { mockConfig } = vi.hoisted(() => ({
  mockConfig: {
    data: {
      app_mode: "saas",
      feature_flags: { enable_oauth_v2_login: false },
    },
  },
}));
vi.mock("#/hooks/query/use-config", () => ({
  useConfig: () => mockConfig,
}));
const { reset } = vi.hoisted(() => ({ reset: vi.fn() }));
vi.mock("posthog-js/react", () => ({ usePostHog: () => ({ reset }) }));

describe("useLogout", () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );

  afterEach(() => {
    mockConfig.data.feature_flags.enable_oauth_v2_login = false;
    client.clear();
    vi.clearAllMocks();
    vi.unstubAllGlobals();
  });

  it("cancels in-flight queries before invalidating the session and clears login data on success", async () => {
    const reload = vi.fn();
    const testWindow = Object.create(window);
    Object.defineProperty(testWindow, "location", { value: { reload } });
    vi.stubGlobal("window", testWindow);
    const polling = client
      .fetchQuery({
        queryKey: ["tasks"],
        queryFn: () => new Promise(() => {}),
      })
      .catch((error) => error);
    vi.mocked(AuthService.logout).mockImplementation(async () => {
      expect(client.isFetching()).toBe(0);
    });
    const { result } = renderHook(() => useLogout(), { wrapper });

    await act(() => result.current.mutateAsync());

    expect(isCancelledError(await polling)).toBe(true);
    expect(AuthService.logout).toHaveBeenCalledWith("saas");
    expect(clearLoginData).toHaveBeenCalledOnce();
    expect(reset).toHaveBeenCalledOnce();
    expect(reload).toHaveBeenCalledOnce();
  });

  function stubLocation(pathname: string, search = "") {
    const location = { pathname, search, reload: vi.fn(), assign: vi.fn() };
    const testWindow = Object.create(window);
    Object.defineProperty(testWindow, "location", { value: location });
    vi.stubGlobal("window", testWindow);
    return location;
  }

  it("lands on the signed-out confirmation after a user-initiated OAuth v2 sign-out", async () => {
    mockConfig.data.feature_flags.enable_oauth_v2_login = true;
    const location = stubLocation("/settings/user", "?tab=profile");
    vi.mocked(AuthService.logout).mockResolvedValue(undefined);
    const { result } = renderHook(() => useLogout(), { wrapper });

    await act(() => result.current.mutateAsync({ userInitiated: true }));

    expect(clearLoginData).toHaveBeenCalledOnce();
    expect(reset).toHaveBeenCalledOnce();
    expect(location.assign).toHaveBeenCalledWith(
      `/login?signed_out=1&returnTo=${encodeURIComponent("/settings/user?tab=profile")}`,
    );
    expect(location.reload).not.toHaveBeenCalled();
  });

  it("omits returnTo when signing out from the home page", async () => {
    mockConfig.data.feature_flags.enable_oauth_v2_login = true;
    const location = stubLocation("/");
    vi.mocked(AuthService.logout).mockResolvedValue(undefined);
    const { result } = renderHook(() => useLogout(), { wrapper });

    await act(() => result.current.mutateAsync({ userInitiated: true }));

    expect(location.assign).toHaveBeenCalledWith("/login?signed_out=1");
  });

  it.each([
    {
      name: "automatic OAuth v2 recovery",
      v2: true,
      userInitiated: false,
    },
    {
      name: "a user-initiated legacy sign-out",
      v2: false,
      userInitiated: true,
    },
  ])("reloads for $name", async ({ v2, userInitiated }) => {
    mockConfig.data.feature_flags.enable_oauth_v2_login = v2;
    const location = stubLocation("/settings");
    vi.mocked(AuthService.logout).mockResolvedValue(undefined);
    const { result } = renderHook(() => useLogout(), { wrapper });

    await act(() => result.current.mutateAsync({ userInitiated }));

    expect(location.reload).toHaveBeenCalledOnce();
    expect(location.assign).not.toHaveBeenCalled();
  });

  it("does not navigate when the logout API fails", async () => {
    mockConfig.data.feature_flags.enable_oauth_v2_login = true;
    const location = stubLocation("/settings");
    vi.mocked(AuthService.logout).mockRejectedValue(new Error("boom"));
    const { result } = renderHook(() => useLogout(), { wrapper });

    await act(async () => {
      await expect(
        result.current.mutateAsync({ userInitiated: true }),
      ).rejects.toThrow("boom");
    });

    expect(location.assign).not.toHaveBeenCalled();
    expect(location.reload).not.toHaveBeenCalled();
  });

  it("keeps login data and allows retry after a logout failure", async () => {
    vi.mocked(AuthService.logout).mockRejectedValue(
      new Error("Service unavailable"),
    );
    const { result } = renderHook(() => useLogout(), { wrapper });

    await act(async () => {
      await expect(result.current.mutateAsync()).rejects.toThrow(
        "Service unavailable",
      );
    });

    expect(clearLoginData).not.toHaveBeenCalled();
    expect(reset).not.toHaveBeenCalled();
    expect(result.current.isPending).toBe(false);
    expect(client.isMutating()).toBe(0);
  });
});
