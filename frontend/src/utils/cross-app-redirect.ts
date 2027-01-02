import type { NavigateFunction, NavigateOptions } from "react-router";
import { getAgentCanvasExtraMountsFromQueryClient } from "./query-client-getters";

// These paths belong to another service or a server-rendered page, not the SPA.
const CROSS_APP_PATH_PREFIXES = [
  "/canvas",
  "/integrations-hub",
  "/external-mcp",
  "/slack",
] as const;

export function isCrossAppPath(destination: string): boolean {
  if (!destination.startsWith("/") || destination.startsWith("//")) {
    return false;
  }

  try {
    const { pathname } = new URL(destination, window.location.origin);
    // The server also lists any extra paths Agent Canvas is served at.
    return [
      ...CROSS_APP_PATH_PREFIXES,
      ...getAgentCanvasExtraMountsFromQueryClient(),
    ].some(
      (prefix) => pathname === prefix || pathname.startsWith(`${prefix}/`),
    );
  } catch {
    return false;
  }
}

export function navigateOrHardRedirect(
  navigate: NavigateFunction,
  destination: string,
  options?: NavigateOptions,
) {
  if (isCrossAppPath(destination)) {
    window.location.replace(destination);
    return;
  }

  navigate(destination, options);
}
