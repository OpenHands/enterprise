/**
 * Path manipulation utilities
 */

/**
 * Strip workspace prefix from file paths
 * Removes the workspace root (/workspace/ or /home/openhands/) and the next
 * directory level from paths
 *
 * @param path - The file path to process
 * @returns The path with workspace prefix removed
 *
 * @example
 * stripWorkspacePrefix("/workspace/repo/src/file.py") // returns "src/file.py"
 * stripWorkspacePrefix("/workspace/my-project/components/Button.tsx") // returns "components/Button.tsx"
 * stripWorkspacePrefix("/home/openhands/project/src/file.py") // returns "src/file.py"
 */
export const stripWorkspacePrefix = (path: string): string => {
  const workspaceMatch = path.match(
    /^\/(?:workspace|home\/openhands)\/[^/]+\/(.*)$/,
  );
  return workspaceMatch ? workspaceMatch[1] : path;
};
