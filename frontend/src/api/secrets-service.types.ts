import { Provider, ProviderToken } from "#/types/settings";

export type CustomSecret = {
  name: string;
  value: string;
  description?: string;
};

/** Scope of a custom secret — personal (owned by the user) or organization. */
export type CustomSecretScope = "personal" | "organization";

/** How a secret reaches a sandbox: as its value ("direct"), or as a
 * placeholder that the secret proxy swaps for the value on requests to the
 * secret's approved hosts ("proxy"). */
export type SecretDelivery = "direct" | "proxy";

/** A secret's delivery and, for "proxy", the hosts that may receive its value. */
export interface SecretDeliverySettings {
  delivery: SecretDelivery;
  proxy_hosts: string[];
}

export type CustomSecretWithoutValue = Omit<CustomSecret, "value"> & {
  /** Whether the secret is personal or shared across the organization.
   * Personal secrets are owned by the current user; organization secrets
   * are shared org-wide and editable only by admins/owners. The backend
   * always returns this field in search/list responses. */
  scope?: CustomSecretScope;
  /** True for secrets the server provides itself (e.g. the system-generated
   * OPENHANDS_API_KEY). They are not stored custom secrets and cannot be
   * edited or deleted. */
  system_managed?: boolean;
  /** How the secret reaches a sandbox. Absent means "direct". */
  delivery?: SecretDelivery;
  /** The hosts the secret proxy may send the value to ("proxy" delivery). */
  proxy_hosts?: string[];
};

/** GET /api/v1/secrets/proxy-delivery: whether the current organization may
 * use proxy delivery (the Super Admin beta, its organization allowlist and the
 * operator's secret proxy). */
export interface SecretProxyAvailability {
  available: boolean;
}

/** Paginated response from GET /api/v1/secrets/search */
export interface CustomSecretPage {
  items: CustomSecretWithoutValue[];
  next_page_id: string | null;
}

/** A read-only token secret injected into sandboxes. Never carries a value. */
export interface OAuthTokenSecret {
  name: string;
  description: string;
  provider: Provider | null;
}

/** Response from GET /api/v1/secrets/oauth-tokens */
export interface OAuthTokenSecretList {
  items: OAuthTokenSecret[];
}

/** @deprecated Use CustomSecretPage instead */
export interface GetSecretsResponse {
  custom_secrets: CustomSecretWithoutValue[];
}

export interface POSTProviderTokens {
  provider_tokens: Record<Provider, ProviderToken>;
}

export interface SearchSecretsParams {
  name__contains?: string;
  page_id?: string;
  limit?: number;
}
