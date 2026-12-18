/** The proxying features an entry can be for; the backend's `KNOWN_PURPOSES`. */
export const PROXY_ALLOWLIST_PURPOSES = ["mcp"] as const;

/** A URL pattern the OpenHands server may connect to on a user's behalf (OHE-4336). */
export interface ProxyAllowlistEntry {
  id: number;
  purpose: string;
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

export interface ProxyAllowlistEntryFields {
  purpose: string;
  scheme: "http" | "https";
  host_pattern: string;
  /** Omitted: 443 for https, 80 for http. */
  port: number | null;
  path_prefix: string;
  description: string | null;
  enabled: boolean;
}
