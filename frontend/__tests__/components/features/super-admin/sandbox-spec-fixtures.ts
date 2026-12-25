import type {
  SandboxSpec,
  SandboxSpecList,
} from "#/api/sandbox-specs-service/sandbox-specs.types";

export const CONFIGMAP_RUNTIME: SandboxSpec = {
  name: "v1_current",
  image: "ghcr.io/openhands/agent-server:1",
  working_dir: "/workspace",
  command: [],
  args: [],
  environment: {},
  resources: null,
  idle_seconds: null,
  persistent_storage_size: null,
  count: 1,
  run_as_user: null,
  run_as_group: null,
  fs_group: null,
  fuse_s3_mount: null,
  source: "file",
  is_private: false,
};

export const LARGE_RUNTIME: SandboxSpec = {
  ...CONFIGMAP_RUNTIME,
  name: "large",
  image: "registry.example/custom:2",
  image_pull_secrets: ["ecr-pull"],
  command: ["agent-server", "--verbose"],
  environment: { HEADER: "X-Key=${SESSION_API_KEY}" },
  resources: {
    requests: { cpu: "1", memory: "2Gi" },
    limits: { cpu: "2", memory: "4Gi", ephemeral_storage: "20Gi" },
  },
  idle_seconds: 900,
  run_as_user: 10001,
  source: "db",
  is_private: true,
};

/** What runtime-api's spec list answers. */
export const runtimeApiSpecs = (
  ...configs: SandboxSpec[]
): SandboxSpecList => ({
  provider: "remote",
  configs,
});
