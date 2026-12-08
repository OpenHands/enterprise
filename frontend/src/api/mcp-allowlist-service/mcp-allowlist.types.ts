/** A URL pattern the OpenHands server may connect to as an MCP server (OHE-4336). */
export interface McpAllowlistEntry {
  id: number;
  scheme: "http" | "https";
  /** An exact host, or `*.suffix` for exactly one label under `suffix`. */
  host_pattern: string;
  port: number;
  path_prefix: string;
  description: string | null;
  enabled: boolean;
  created_by: string | null;
  updated_by: string | null;
  created_at: string;
  updated_at: string;
}

export interface McpAllowlistEntryFields {
  scheme: "http" | "https";
  host_pattern: string;
  /** Omitted: 443 for https, 80 for http. */
  port: number | null;
  path_prefix: string;
  description: string | null;
  enabled: boolean;
}
