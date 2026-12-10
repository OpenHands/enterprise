import { openHands } from "../open-hands-axios";
import type {
  CreateSandboxSpecParams,
  SandboxSpec,
  SandboxSpecFields,
  SandboxSpecResourceValues,
} from "./sandbox-specs.types";

/**
 * What a Super Admin lets Org Admins set on the sandbox specs they manage.
 * `null` is not limited.
 */
export interface OrgSandboxSpecLimits {
  /** Sandbox specs one organization may own. */
  max_specs: number | null;
  /** Warm instances of one sandbox spec. */
  max_warm_instances: number | null;
  max_cpu: string | null;
  max_memory: string | null;
  max_idle_seconds: number | null;
}

export interface OrgSandboxSpecList {
  configs: SandboxSpec[];
  limits: OrgSandboxSpecLimits;
}

const LIMITS_PATH = "/api/admin/org-sandbox-spec-limits";

const basePath = (orgId: string) => `/api/organizations/${orgId}/sandbox-specs`;

const cpuAndMemory = (values?: SandboxSpecResourceValues | null) =>
  values ? { cpu: values.cpu ?? null, memory: values.memory ?? null } : null;

/** Only what an Org Admin may set: the API refuses any other field. */
const toOrgFields = (fields: SandboxSpecFields) => ({
  image: fields.image,
  working_dir: fields.working_dir,
  command: fields.command,
  args: fields.args,
  environment: fields.environment,
  resources: fields.resources && {
    requests: cpuAndMemory(fields.resources.requests),
    limits: cpuAndMemory(fields.resources.limits),
  },
  idle_seconds: fields.idle_seconds,
  count: fields.count ?? 0,
});

/**
 * The sandbox specs an organization's admins manage for it, and the limits a
 * Super Admin sets on them. The org routes need the `edit_org_settings`
 * permission and the `enable_org_sandbox_specs` flag.
 */
export const orgSandboxSpecsService = {
  list: async (orgId: string) => {
    const { data } = await openHands.get<OrgSandboxSpecList>(basePath(orgId));
    return data;
  },

  create: async (
    orgId: string,
    { name, ...fields }: CreateSandboxSpecParams,
  ) => {
    const { data } = await openHands.post<SandboxSpec>(basePath(orgId), {
      name,
      ...toOrgFields(fields),
    });
    return data;
  },

  update: async (
    orgId: string,
    { name, ...fields }: CreateSandboxSpecParams,
  ) => {
    const { data } = await openHands.put<SandboxSpec>(
      `${basePath(orgId)}/${encodeURIComponent(name)}`,
      toOrgFields(fields),
    );
    return data;
  },

  delete: async (orgId: string, name: string) => {
    await openHands.delete(`${basePath(orgId)}/${encodeURIComponent(name)}`);
  },

  getLimits: async () => {
    const { data } = await openHands.get<OrgSandboxSpecLimits>(LIMITS_PATH);
    return data;
  },

  updateLimits: async (limits: OrgSandboxSpecLimits) => {
    const { data } = await openHands.put<OrgSandboxSpecLimits>(
      LIMITS_PATH,
      limits,
    );
    return data;
  },
};
