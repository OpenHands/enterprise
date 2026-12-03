import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook } from "@testing-library/react";
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import EventService from "#/api/event-service/event-service.api";
import { useRespondToConfirmation } from "#/hooks/mutation/use-respond-to-confirmation";

function renderMutation() {
  const queryClient = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  return renderHook(() => useRespondToConfirmation(), { wrapper }).result;
}

describe("useRespondToConfirmation", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("sends a managed decision to the App Server with the server-reported request id only", async () => {
    const appServer = vi
      .spyOn(EventService, "submitExplicitConfirmationDecision")
      .mockResolvedValue({} as never);
    const direct = vi.spyOn(EventService, "respondToConfirmation");

    const result = renderMutation();
    await result.current.mutateAsync({
      route: "managed",
      conversationId: "conv-1",
      requestId: "req-1",
      accept: true,
    });

    expect(direct).not.toHaveBeenCalled();
    expect(appServer).toHaveBeenCalledWith("conv-1", {
      request_id: "req-1",
      accept: true,
    });
  });

  it("never falls back to the direct path when a managed request id is missing", async () => {
    const appServer = vi.spyOn(
      EventService,
      "submitExplicitConfirmationDecision",
    );
    const direct = vi.spyOn(EventService, "respondToConfirmation");

    const result = renderMutation();
    await expect(
      result.current.mutateAsync({
        route: "managed",
        conversationId: "conv-1",
        requestId: "",
        accept: true,
      }),
    ).rejects.toThrow();

    expect(appServer).not.toHaveBeenCalled();
    expect(direct).not.toHaveBeenCalled();
  });

  it("keeps the existing direct runtime path for the direct route", async () => {
    const appServer = vi.spyOn(
      EventService,
      "submitExplicitConfirmationDecision",
    );
    const direct = vi
      .spyOn(EventService, "respondToConfirmation")
      .mockResolvedValue({ success: true });

    const result = renderMutation();
    await result.current.mutateAsync({
      route: "direct",
      conversationId: "conv-1",
      conversationUrl: "http://runtime.test/api/conversations/conv-1",
      sessionApiKey: "session-key",
      accept: false,
    });

    expect(appServer).not.toHaveBeenCalled();
    expect(direct).toHaveBeenCalledWith(
      "conv-1",
      "http://runtime.test/api/conversations/conv-1",
      { accept: false },
      "session-key",
    );
  });
});
