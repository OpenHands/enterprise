import { http, HttpResponse } from "msw";
import type {
  CreateSandboxSpecParams,
  UpdateSandboxSpecAccessParams,
  SandboxProvider,
  SandboxProviderCount,
  SandboxSpec,
  SandboxSpecAccess,
  SandboxSpecBuild,
  SandboxSpecFields,
  SandboxSpecList,
  SandboxSpecTest,
} from "#/api/sandbox-specs-service/sandbox-specs.types";
import { randomUUID } from "#/utils/random-uuid";

let sandboxSpecs: SandboxSpec[] = [
  {
    name: "v1_current",
    image: "ghcr.io/openhands/agent-server:latest",
    working_dir: "/home/openhands/workspace",
    command: [],
    args: [],
    environment: {},
    resources: {
      requests: { cpu: "500m", memory: "2Gi" },
      limits: { cpu: "2", memory: "4Gi" },
    },
    idle_seconds: 1800,
    persistent_storage_size: null,
    count: 1,
    run_as_user: null,
    run_as_group: null,
    fs_group: null,
    fuse_s3_mount: null,
    source: "file",
    is_private: false,
  },
];

const BUILD_MS = 15_000;

const readyBuild = (): SandboxSpecBuild => ({
  id: `tpl-${randomUUID()}`,
  state: "ready",
  error: null,
  state_changed_at: new Date().toISOString(),
  sandboxes_use: "this",
});

const openSandboxSpec = (
  name: string,
  fields: Partial<SandboxSpec>,
): SandboxSpec => ({
  name,
  image: null,
  working_dir: "/workspace/project",
  command: [],
  args: [],
  environment: {},
  resources: {
    limits: { cpu: "2", memory: "4Gi", ephemeral_storage: "16Gi" },
  },
  idle_seconds: null,
  persistent_storage_size: null,
  count: null,
  run_as_user: null,
  run_as_group: null,
  fs_group: null,
  fuse_s3_mount: null,
  source: "db",
  is_private: false,
  build: readyBuild(),
  ...fields,
});

let openSandboxSpecs: SandboxSpec[] = [
  openSandboxSpec("default", { source: "built_in" }),
  openSandboxSpec("data-science", {
    image: "registry.example.com/data-science:3",
    resources: {
      limits: { cpu: "8", memory: "32Gi", ephemeral_storage: "64Gi" },
    },
    build: {
      ...readyBuild(),
      state: "failed",
      error:
        "The image could not be pulled: registry.example.com/data-science:3 was not found",
      sandboxes_use: "previous",
    },
  }),
];

const updateOpenSandboxSpec = (name: string, fields: Partial<SandboxSpec>) => {
  openSandboxSpecs = openSandboxSpecs.map((spec) =>
    spec.name === name ? { ...spec, ...fields } : spec,
  );
};

/** Starts a build of the spec that is ready a little later. */
const build = (name: string): SandboxSpecBuild => {
  const previous = openSandboxSpecs.find((spec) => spec.name === name)?.build;
  const started: SandboxSpecBuild = {
    ...readyBuild(),
    state: "building",
    sandboxes_use: previous?.sandboxes_use ? "previous" : null,
  };
  updateOpenSandboxSpec(name, { build: started });
  setTimeout(
    () => updateOpenSandboxSpec(name, { build: readyBuild() }),
    BUILD_MS,
  );
  return started;
};

const isRemote = (request: Request) =>
  new URL(request.url).searchParams.get("provider") === "remote";

let accessOrgs: SandboxSpecAccess["orgs"] = [];

/** OpenSandbox is the active provider and answers a request that names none. */
const OPENSANDBOX_HANDLERS = [
  http.get("/api/admin/sandbox-providers", () =>
    HttpResponse.json<{ providers: SandboxProvider[] }>({
      providers: [
        { name: "opensandbox", is_active: true, has_specs: true },
        { name: "remote", is_active: false, has_specs: true },
      ],
    }),
  ),

  http.get("/api/admin/sandbox-providers/:name/count", () =>
    HttpResponse.json<SandboxProviderCount>({
      sandboxes: 37,
      running: 4,
      is_complete: true,
    }),
  ),

  http.get("/api/admin/warm-runtimes", ({ request }) =>
    isRemote(request)
      ? undefined
      : HttpResponse.json<SandboxSpecList>({
          provider: "opensandbox",
          default_image: "ghcr.io/openhands/agent-server:1.73.1-python",
          configs: openSandboxSpecs,
        }),
  ),

  http.post("/api/admin/warm-runtimes", async ({ request }) => {
    if (isRemote(request)) {
      return undefined;
    }
    const { name, ...fields } =
      (await request.json()) as CreateSandboxSpecParams;
    openSandboxSpecs = [
      ...openSandboxSpecs,
      openSandboxSpec(name, { ...fields, build: null }),
    ];
    build(name);
    return HttpResponse.json(
      openSandboxSpecs.find((spec) => spec.name === name),
      { status: 201 },
    );
  }),

  http.put("/api/admin/warm-runtimes/:name", async ({ params, request }) => {
    if (isRemote(request)) {
      return undefined;
    }
    const name = String(params.name);
    updateOpenSandboxSpec(name, (await request.json()) as SandboxSpecFields);
    build(name);
    return HttpResponse.json(
      openSandboxSpecs.find((spec) => spec.name === name),
    );
  }),

  http.delete("/api/admin/warm-runtimes/:name", ({ params, request }) => {
    if (isRemote(request)) {
      return undefined;
    }
    openSandboxSpecs = openSandboxSpecs.filter(
      (spec) => spec.name !== params.name,
    );
    return new HttpResponse(null, { status: 204 });
  }),

  http.post("/api/admin/warm-runtimes/:name/build", ({ params }) =>
    HttpResponse.json(build(String(params.name))),
  ),
];

export const SANDBOX_SPECS_HANDLERS = [
  ...OPENSANDBOX_HANDLERS,

  http.get("/api/admin/warm-runtimes", () =>
    HttpResponse.json<SandboxSpecList>({
      provider: "remote",
      configs: sandboxSpecs,
    }),
  ),

  http.get("/api/admin/warm-runtimes/egress-groups", () =>
    HttpResponse.json({
      supported: true,
      groups: ["restricted", "partner-apis"],
      label_key: "sandbox.openhands.dev/egress-group",
    }),
  ),

  http.post("/api/admin/warm-runtimes", async ({ request }) => {
    const body = (await request.json()) as CreateSandboxSpecParams;
    if (sandboxSpecs.some((runtime) => runtime.name === body.name)) {
      return HttpResponse.json(
        { detail: `Sandbox spec "${body.name}" already exists` },
        { status: 409 },
      );
    }
    const created: SandboxSpec = { ...body, source: "db", is_private: false };
    sandboxSpecs = [...sandboxSpecs, created];
    return HttpResponse.json(created, { status: 201 });
  }),

  http.put("/api/admin/warm-runtimes/:name", async ({ params, request }) => {
    const body = (await request.json()) as SandboxSpecFields;
    const name = String(params.name);
    if (!sandboxSpecs.some((runtime) => runtime.name === name)) {
      return HttpResponse.json(
        { detail: `Sandbox spec "${name}" not found` },
        { status: 404 },
      );
    }
    const current = sandboxSpecs.find((runtime) => runtime.name === name)!;
    const updated: SandboxSpec = {
      ...body,
      name,
      source: "db",
      is_private: current.is_private,
    };
    sandboxSpecs = sandboxSpecs.map((runtime) =>
      runtime.name === name ? updated : runtime,
    );
    return HttpResponse.json(updated);
  }),

  http.get("/api/admin/warm-runtimes/:name/access", ({ params }) => {
    const runtime = [...sandboxSpecs, ...openSandboxSpecs].find(
      (item) => item.name === params.name,
    );
    if (!runtime) {
      return HttpResponse.json({ detail: "not found" }, { status: 404 });
    }
    return HttpResponse.json<SandboxSpecAccess>({
      is_private: runtime.is_private,
      orgs: runtime.is_private ? accessOrgs : [],
    });
  }),

  http.put(
    "/api/admin/warm-runtimes/:name/access",
    async ({ params, request }) => {
      const body = (await request.json()) as Omit<
        UpdateSandboxSpecAccessParams,
        "name"
      >;
      const name = String(params.name);
      if (!sandboxSpecs.some((runtime) => runtime.name === name)) {
        return HttpResponse.json({ detail: "not found" }, { status: 404 });
      }
      sandboxSpecs = sandboxSpecs.map((runtime) =>
        runtime.name === name
          ? { ...runtime, is_private: body.is_private }
          : runtime,
      );
      accessOrgs = body.is_private
        ? body.org_ids.map((id) => ({ id, name: id }))
        : [];
      return HttpResponse.json<SandboxSpecAccess>({
        is_private: body.is_private,
        orgs: accessOrgs,
      });
    },
  ),

  http.delete("/api/admin/warm-runtimes/:name", ({ params }) => {
    const name = String(params.name);
    sandboxSpecs = sandboxSpecs.filter((runtime) => runtime.name !== name);
    return new HttpResponse(null, { status: 204 });
  }),

  http.post("/api/admin/warm-runtimes/:name/test", () =>
    HttpResponse.json({
      id: `spec-test-${randomUUID().replaceAll("-", "")}`,
    }),
  ),

  http.get("/api/admin/warm-runtimes/:name/test/:id", () =>
    HttpResponse.json<SandboxSpecTest>({
      status: "passed",
      reason: null,
      detail: null,
    }),
  ),

  http.delete(
    "/api/admin/warm-runtimes/:name/test/:id",
    () => new HttpResponse(null, { status: 204 }),
  ),
];
