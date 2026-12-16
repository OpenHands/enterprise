import { http, HttpResponse } from "msw";
import type {
  CreateSandboxSpecParams,
  UpdateSandboxSpecAccessParams,
  SandboxSpec,
  SandboxSpecAccess,
  SandboxSpecFields,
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

let accessOrgs: SandboxSpecAccess["orgs"] = [];

export const SANDBOX_SPECS_HANDLERS = [
  http.get("/api/admin/warm-runtimes", () =>
    HttpResponse.json({ configs: sandboxSpecs }),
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
    const runtime = sandboxSpecs.find((item) => item.name === params.name);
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
