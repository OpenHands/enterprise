/**
 * Helper function to transform VS Code URLs
 *
 * This function checks if a VS Code URL points to localhost and replaces it with
 * the current window's hostname if they don't match.
 *
 * @param vsCodeUrl The original VS Code URL from the backend
 * @returns The transformed URL with the correct hostname
 */
export function transformVSCodeUrl(vsCodeUrl: string | null): string | null {
  if (!vsCodeUrl) return null;

  try {
    const url = new URL(vsCodeUrl);

    // Check if the URL points to localhost
    if (
      url.hostname === "localhost" &&
      window.location.hostname !== "localhost"
    ) {
      // Replace localhost with the current hostname
      url.hostname = window.location.hostname;
      return url.toString();
    }

    return vsCodeUrl;
  } catch {
    // Silently handle the error and return the original URL
    return vsCodeUrl;
  }
}

/**
 * Replaces the `tkn` of an exposed VS Code URL with the one the agent server
 * advertises. The app server cannot compute it: since agent-server v1.67.0 the
 * editor token is random per process and is no longer the session API key.
 *
 * @param exposedUrl The VSCODE exposed URL from the sandbox
 * @param agentServerUrl The URL returned by the agent server's `/api/vscode/url`
 * @returns The exposed URL carrying the editor token, or null if the agent
 *   server's URL has none
 */
export function withEditorToken(
  exposedUrl: string,
  agentServerUrl: string,
): string | null {
  const token = new URL(agentServerUrl).searchParams.get("tkn");
  if (!token) return null;
  const url = new URL(exposedUrl);
  url.searchParams.set("tkn", token);
  return url.toString();
}
