import { openHands } from "../open-hands-axios";

/** A sandbox spec the organization is granted, and whether it allows it. */
export interface SandboxAccessSpec {
  id: string;
  display_name: string;
  /** CPU limit (else request), where runtime-api reports one. */
  cpu: string | null;
  /** Memory limit (else request), where runtime-api reports one. */
  memory: string | null;
  allowed: boolean;
  is_default: boolean;
}

export interface SandboxAccess {
  /** False until an Org Admin saves: every granted spec is allowed. */
  restricted: boolean;
  default_sandbox_spec_name: string | null;
  specs: SandboxAccessSpec[];
}

export interface SandboxAccessUpdate {
  /** `null` removes the allowlist. A list must hold the default. */
  allowed_sandbox_spec_names: string[] | null;
  default_sandbox_spec_name: string | null;
}

const path = (orgId: string) => `/api/organizations/${orgId}/sandbox-access`;

/**
 * Organization > Sandbox Access: which of the sandbox specs a Super Admin
 * granted the org its members may use, and the org's default. Needs the
 * `edit_org_settings` permission and the `enable_org_sandbox_specs` flag.
 */
export const orgSandboxAccessService = {
  get: async (orgId: string) => {
    const { data } = await openHands.get<SandboxAccess>(path(orgId));
    return data;
  },

  update: async (orgId: string, update: SandboxAccessUpdate) => {
    const { data } = await openHands.put<SandboxAccess>(path(orgId), update);
    return data;
  },
};
