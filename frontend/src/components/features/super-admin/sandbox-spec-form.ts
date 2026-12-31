import type {
  SandboxSpec,
  SandboxSpecFields,
  SandboxSpecResourceValues,
  SandboxSpecResources,
} from "#/api/sandbox-specs-service/sandbox-specs.types";

export const SANDBOX_SPEC_NAME_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$/;

const DEFAULT_WORKING_DIR = "/home/openhands/workspace";

export interface SandboxSpecFormState {
  name: string;
  image: string;
  /** One secret name per line. */
  imagePullSecrets: string;
  workingDir: string;
  /** One entry per line. */
  command: string;
  /** One entry per line. */
  args: string;
  /** `KEY=value`, one per line. */
  environment: string;
  cpuRequest: string;
  cpuLimit: string;
  memoryRequest: string;
  memoryLimit: string;
  ephemeralStorageRequest: string;
  ephemeralStorageLimit: string;
  idleSeconds: string;
  count: string;
  persistentStorageSize: string;
  runAsUser: string;
  runAsGroup: string;
  fsGroup: string;
  fuseS3Mount: boolean;
  /** Empty for no egress group. */
  egressGroup: string;
}

export type SandboxSpecFormErrorKey =
  | "name"
  | "image"
  | "workingDir"
  | "environment"
  | "idleSeconds"
  | "count"
  | "runAsUser"
  | "runAsGroup"
  | "fsGroup"
  | "egressGroup"
  | "cpuLimit"
  | "memoryLimit"
  | "ephemeralStorageLimit";

export type SandboxSpecFormErrors = Partial<
  Record<
    SandboxSpecFormErrorKey,
    "required" | "invalid" | "integer" | "warm" | "fuse"
  >
> & { environmentLine?: number };

export const EMPTY_SANDBOX_SPEC_FORM: SandboxSpecFormState = {
  name: "",
  image: "",
  imagePullSecrets: "",
  workingDir: DEFAULT_WORKING_DIR,
  command: "",
  args: "",
  environment: "",
  cpuRequest: "",
  cpuLimit: "",
  memoryRequest: "",
  memoryLimit: "",
  ephemeralStorageRequest: "",
  ephemeralStorageLimit: "",
  idleSeconds: "",
  count: "",
  persistentStorageSize: "",
  runAsUser: "",
  runAsGroup: "",
  fsGroup: "",
  fuseS3Mount: false,
  egressGroup: "",
};

/** What a new OpenSandbox spec starts with. */
export const EMPTY_OPENSANDBOX_SPEC_FORM: SandboxSpecFormState = {
  ...EMPTY_SANDBOX_SPEC_FORM,
  workingDir: "/workspace/project",
  cpuLimit: "2",
  memoryLimit: "4Gi",
  ephemeralStorageLimit: "16Gi",
};

const fromLines = (text: string) =>
  text
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);

const toNumberString = (value: number | null | undefined) =>
  value === null || value === undefined ? "" : String(value);

const toEnvironmentText = (environment: Record<string, string>) =>
  Object.entries(environment)
    .map(([key, value]) => `${key}=${value}`)
    .join("\n");

export const toFormState = (runtime: SandboxSpec): SandboxSpecFormState => ({
  name: runtime.name,
  image: runtime.image ?? "",
  imagePullSecrets: (runtime.image_pull_secrets ?? []).join("\n"),
  workingDir: runtime.working_dir,
  command: runtime.command.join("\n"),
  args: runtime.args.join("\n"),
  environment: toEnvironmentText(runtime.environment),
  cpuRequest: runtime.resources?.requests?.cpu ?? "",
  cpuLimit: runtime.resources?.limits?.cpu ?? "",
  memoryRequest: runtime.resources?.requests?.memory ?? "",
  memoryLimit: runtime.resources?.limits?.memory ?? "",
  ephemeralStorageRequest: runtime.resources?.requests?.ephemeral_storage ?? "",
  ephemeralStorageLimit: runtime.resources?.limits?.ephemeral_storage ?? "",
  idleSeconds: toNumberString(runtime.idle_seconds),
  count: toNumberString(runtime.count),
  persistentStorageSize: runtime.persistent_storage_size ?? "",
  runAsUser: toNumberString(runtime.run_as_user),
  runAsGroup: toNumberString(runtime.run_as_group),
  fsGroup: toNumberString(runtime.fs_group),
  fuseS3Mount: runtime.fuse_s3_mount ?? false,
  egressGroup: runtime.egress_group ?? "",
});

/** Returns the 1-based number of the first line that is not `KEY=value`. */
const findInvalidEnvironmentLine = (text: string) => {
  const lines = text.split("\n");
  const index = lines.findIndex((line) => {
    const trimmed = line.trim();
    return trimmed !== "" && trimmed.indexOf("=") < 1;
  });
  return index === -1 ? null : index + 1;
};

const parseEnvironment = (text: string) =>
  Object.fromEntries(
    fromLines(text).map((line) => {
      const separator = line.indexOf("=");
      return [line.slice(0, separator).trim(), line.slice(separator + 1)];
    }),
  );

const isNonNegativeInteger = (value: string) => /^\d+$/.test(value.trim());

const integerError = (value: string, minimum: number) => {
  if (!value.trim()) {
    return undefined;
  }
  return isNonNegativeInteger(value) && Number(value) >= minimum
    ? undefined
    : ("integer" as const);
};

export const validateSandboxSpecForm = (
  form: SandboxSpecFormState,
  { isNew }: { isNew: boolean },
): SandboxSpecFormErrors => {
  const errors: SandboxSpecFormErrors = {};
  if (isNew) {
    if (!form.name.trim()) {
      errors.name = "required";
    } else if (!SANDBOX_SPEC_NAME_PATTERN.test(form.name.trim())) {
      errors.name = "invalid";
    }
  }
  if (!form.image.trim()) {
    errors.image = "required";
  }
  if (!form.workingDir.trim()) {
    errors.workingDir = "required";
  }
  const environmentLine = findInvalidEnvironmentLine(form.environment);
  if (environmentLine !== null) {
    errors.environment = "invalid";
    errors.environmentLine = environmentLine;
  }
  errors.idleSeconds = integerError(form.idleSeconds, 1);
  errors.count = integerError(form.count, 0);
  errors.runAsUser = integerError(form.runAsUser, 0);
  errors.runAsGroup = integerError(form.runAsGroup, 0);
  errors.fsGroup = integerError(form.fsGroup, 0);
  // A grouped spec never keeps warm instances or a fuse mount: its sandboxes
  // always start on a fresh pod that carries the group's label.
  if (form.egressGroup) {
    if (form.fuseS3Mount) {
      errors.egressGroup = "fuse";
    } else if (!errors.count && Number(form.count.trim() || "0") > 0) {
      errors.egressGroup = "warm";
    }
  }
  return Object.fromEntries(
    Object.entries(errors).filter(([, value]) => value !== undefined),
  );
};

const patternError = (value: string, pattern: RegExp) =>
  pattern.test(value.trim()) ? undefined : ("invalid" as const);

/** An OpenSandbox spec has a fixed size, and may leave out the image. */
export const validateOpenSandboxSpecForm = (
  form: SandboxSpecFormState,
  options: { isNew: boolean },
): SandboxSpecFormErrors => {
  const { image, ...errors } = validateSandboxSpecForm(form, options);
  errors.cpuLimit = patternError(form.cpuLimit, /^[1-9]\d*$/);
  errors.memoryLimit = patternError(form.memoryLimit, /^[1-9]\d*(Mi|Gi)$/);
  errors.ephemeralStorageLimit = patternError(
    form.ephemeralStorageLimit,
    /^[1-9]\d*(Mi|Gi)$/,
  );
  return Object.fromEntries(
    Object.entries(errors).filter(([, value]) => value !== undefined),
  );
};

const resourceValues = (
  cpu: string,
  memory: string,
  ephemeralStorage: string,
): SandboxSpecResourceValues | null => {
  const values: SandboxSpecResourceValues = {};
  if (cpu.trim()) values.cpu = cpu.trim();
  if (memory.trim()) values.memory = memory.trim();
  if (ephemeralStorage.trim()) {
    values.ephemeral_storage = ephemeralStorage.trim();
  }
  return Object.keys(values).length > 0 ? values : null;
};

const buildResources = (
  form: SandboxSpecFormState,
): SandboxSpecResources | null => {
  const requests = resourceValues(
    form.cpuRequest,
    form.memoryRequest,
    form.ephemeralStorageRequest,
  );
  const limits = resourceValues(
    form.cpuLimit,
    form.memoryLimit,
    form.ephemeralStorageLimit,
  );
  if (!requests && !limits) {
    return null;
  }
  return { requests, limits };
};

const toOptionalNumber = (value: string) =>
  value.trim() ? Number(value) : null;

const toOptionalLines = (text: string) => {
  const lines = fromLines(text);
  return lines.length > 0 ? lines : undefined;
};

/** Assumes `validateSandboxSpecForm` returned no errors. */
export const buildSandboxSpecPayload = (
  form: SandboxSpecFormState,
): SandboxSpecFields => ({
  image: form.image.trim() || null,
  working_dir: form.workingDir.trim(),
  command: fromLines(form.command),
  args: fromLines(form.args),
  environment: parseEnvironment(form.environment),
  resources: buildResources(form),
  idle_seconds: toOptionalNumber(form.idleSeconds),
  persistent_storage_size: form.persistentStorageSize.trim() || null,
  count: toOptionalNumber(form.count),
  run_as_user: toOptionalNumber(form.runAsUser),
  run_as_group: toOptionalNumber(form.runAsGroup),
  fs_group: toOptionalNumber(form.fsGroup),
  fuse_s3_mount: form.fuseS3Mount || null,
  // Left out of the request when empty: a save replaces the whole spec.
  image_pull_secrets: toOptionalLines(form.imagePullSecrets),
  // Left out when empty, which saves the spec without a group.
  egress_group: form.egressGroup || undefined,
});

/** "2 · 4Gi" (CPU · memory) from a runtime's limits, falling back to requests. */
export const summarizeResources = (runtime: SandboxSpec) => {
  const { requests, limits } = runtime.resources ?? {};
  const cpu = limits?.cpu ?? requests?.cpu;
  const memory = limits?.memory ?? requests?.memory;
  return [cpu, memory].filter(Boolean).join(" · ");
};
