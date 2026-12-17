export interface SandboxSpecResourceValues {
  cpu?: string | null;
  memory?: string | null;
  ephemeral_storage?: string | null;
}

export interface SandboxSpecResources {
  requests?: SandboxSpecResourceValues | null;
  limits?: SandboxSpecResourceValues | null;
}

/** The settings a super admin can change; everything but `name`. */
export interface SandboxSpecFields {
  image: string;
  working_dir: string;
  command: string[];
  args: string[];
  environment: Record<string, string>;
  resources: SandboxSpecResources | null;
  idle_seconds: number | null;
  persistent_storage_size: string | null;
  count: number | null;
  run_as_user: number | null;
  run_as_group: number | null;
  fs_group: number | null;
  fuse_s3_mount: boolean | null;
  /** Names of image pull secrets in the sandbox namespace. */
  image_pull_secrets?: string[] | null;
  /**
   * A named egress group from runtime-api's catalog. Sandboxes of a grouped
   * spec always start on a fresh pod labelled with it, so `count` must be 0.
   */
  egress_group?: string | null;
}

/** `db` was saved through runtime-api's API; `file` comes from its ConfigMap. */
export type SandboxSpecSource = "db" | "file";

export interface SandboxSpec extends SandboxSpecFields {
  name: string;
  source: SandboxSpecSource | null;
  /** A private runtime is usable only by the organizations granted access. */
  is_private: boolean;
}

export interface SandboxSpecAccessOrg {
  id: string;
  name: string;
}

export interface SandboxSpecAccess {
  is_private: boolean;
  orgs: SandboxSpecAccessOrg[];
}

export interface UpdateSandboxSpecAccessParams {
  name: string;
  is_private: boolean;
  org_ids: string[];
}

export interface SandboxSpecList {
  configs: SandboxSpec[];
}

/** The egress groups a deployment admin configured on runtime-api. */
export interface SandboxSpecEgressGroups {
  /** False when runtime-api cannot label sandboxes by group. */
  supported: boolean;
  groups: string[];
  /** The pod label a grouped sandbox carries. */
  label_key: string;
}

export type CreateSandboxSpecParams = SandboxSpecFields & { name: string };

export type SandboxSpecTestReason =
  | "image_not_found"
  | "permission_denied"
  | "invalid_resources"
  | "timeout"
  | "unknown";

/** Whether a sandbox started from the spec, and why not. */
export interface SandboxSpecTest {
  status: "starting" | "passed" | "failed";
  reason: SandboxSpecTestReason | null;
  /** What the runtime reported about the sandbox, in its own words. */
  detail: string | null;
}
