import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import V1ConversationService from "#/api/conversation-service/v1-conversation-service.api";
import { useUnifiedVSCodeUrl } from "#/hooks/query/use-unified-vscode-url";
import { useBatchAppConversations } from "#/hooks/query/use-batch-app-conversations";
import { useBatchSandboxes } from "#/hooks/query/use-batch-sandboxes";

vi.mock("#/hooks/use-conversation-id", () => ({
  useConversationId: () => ({ conversationId: "conv-1" }),
}));
vi.mock("#/hooks/use-runtime-is-ready", () => ({
  useRuntimeIsReady: () => true,
}));
vi.mock("#/hooks/query/use-batch-app-conversations");
vi.mock("#/hooks/query/use-batch-sandboxes");

const SESSION_API_KEY = "a".repeat(32);
const EDITOR_TOKEN = "b".repeat(64);

const mockSandbox = (exposedUrls: { name: string; url: string }[]) => {
  vi.mocked(useBatchAppConversations).mockReturnValue({
    data: [{ sandbox_id: "sb-1" }],
    isLoading: false,
  } as never);
  vi.mocked(useBatchSandboxes).mockReturnValue({
    data: [
      {
        id: "sb-1",
        status: "RUNNING",
        session_api_key: SESSION_API_KEY,
        exposed_urls: exposedUrls,
      },
    ],
    isLoading: false,
  } as never);
};

const renderHookWithClient = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return renderHook(() => useUnifiedVSCodeUrl(), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
};

describe("useUnifiedVSCodeUrl", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("uses the editor token reported by the agent server, not the session API key", async () => {
    mockSandbox([
      { name: "AGENT_SERVER", url: "https://rt-1.example.dev" },
      {
        name: "VSCODE",
        url: `https://vscode-rt-1.example.dev/?tkn=${SESSION_API_KEY}&folder=%2Fworkspace%2Fproject`,
      },
    ]);
    const getVSCodeUrl = vi
      .spyOn(V1ConversationService, "getVSCodeUrl")
      .mockResolvedValue({
        vscode_url: `http://localhost:60001/?tkn=${EDITOR_TOKEN}&folder=workspace`,
      });

    const { result } = renderHookWithClient();

    await waitFor(() => expect(result.current.data?.url).toBeTruthy());

    const url = new URL(result.current.data!.url!);
    expect(url.origin).toBe("https://vscode-rt-1.example.dev");
    expect(url.searchParams.get("tkn")).toBe(EDITOR_TOKEN);
    expect(url.searchParams.get("folder")).toBe("/workspace/project");
    expect(getVSCodeUrl).toHaveBeenCalledWith(
      "conv-1",
      "https://rt-1.example.dev/api/conversations/conv-1",
      SESSION_API_KEY,
    );
  });

  it("keeps a path-prefixed agent server URL when asking for the editor token", async () => {
    mockSandbox([
      { name: "AGENT_SERVER", url: "https://host.example.dev/rt-1" },
      {
        name: "VSCODE",
        url: `https://host.example.dev/rt-1/vscode?tkn=${SESSION_API_KEY}&folder=%2Fworkspace%2Fproject`,
      },
    ]);
    const getVSCodeUrl = vi
      .spyOn(V1ConversationService, "getVSCodeUrl")
      .mockResolvedValue({
        vscode_url: `http://localhost:60001/rt-1/vscode/?tkn=${EDITOR_TOKEN}&folder=workspace`,
      });

    const { result } = renderHookWithClient();

    await waitFor(() => expect(result.current.data?.url).toBeTruthy());

    expect(getVSCodeUrl.mock.calls[0][1]).toBe(
      "https://host.example.dev/rt-1/api/conversations/conv-1",
    );
    const url = new URL(result.current.data!.url!);
    expect(url.pathname).toBe("/rt-1/vscode");
    expect(url.searchParams.get("tkn")).toBe(EDITOR_TOKEN);
  });

  it("reports the editor as unavailable when the agent server advertises no URL", async () => {
    mockSandbox([
      { name: "AGENT_SERVER", url: "https://rt-1.example.dev" },
      {
        name: "VSCODE",
        url: `https://vscode-rt-1.example.dev/?tkn=${SESSION_API_KEY}&folder=%2Fworkspace%2Fproject`,
      },
    ]);
    vi.spyOn(V1ConversationService, "getVSCodeUrl").mockResolvedValue({
      vscode_url: null,
    });

    const { result } = renderHookWithClient();

    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.data?.url).toBeNull();
    expect(result.current.data?.error).toBe("VSCODE$URL_NOT_AVAILABLE");
  });
});
