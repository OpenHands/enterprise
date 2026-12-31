import { useSearchParams } from "react-router";
import type { SandboxSpecProvider } from "#/api/sandbox-specs-service/sandbox-specs.types";

/**
 * The provider whose sandbox specs the page is about, from `?provider=`. Without
 * one the API picks the active provider. `search` keeps it in a link.
 */
export const useSandboxSpecProvider = () => {
  const [params] = useSearchParams();
  const value = params.get("provider");
  const provider: SandboxSpecProvider | undefined =
    value === "remote" || value === "opensandbox" ? value : undefined;
  return { provider, search: provider ? `?provider=${provider}` : "" };
};
