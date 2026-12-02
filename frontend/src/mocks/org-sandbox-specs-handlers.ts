import { http, HttpResponse } from "msw";
import type { OrgSandboxSpecLimits } from "#/api/sandbox-specs-service/org-sandbox-specs-service.api";
import type {
  CreateSandboxSpecParams,
  SandboxSpec,
  SandboxSpecFields,
} from "#/api/sandbox-specs-service/sandbox-specs.types";

const BASE = "/api/organizations/:orgId/sandbox-specs";
const LIMITS = "/api/admin/org-sandbox-spec-limits";

let limits: OrgSandboxSpecLimits = {
  max_specs: 3,
  max_warm_instances: 2,
  max_cpu: "4",
  max_memory: "8Gi",
  max_idle_seconds: 3600,
};

let orgSandboxSpecs: SandboxSpec[] = [];

/** The real API also checks CPU and memory; the mock keeps to the counts. */
const limitError = (body: Partial<SandboxSpecFields>) => {
  const { max_warm_instances: maxWarm, max_idle_seconds: maxIdle } = limits;
  if (maxWarm !== null && (body.count ?? 0) > maxWarm) {
    return `Warm instances ${body.count} is above the maximum of ${maxWarm} set by a Super Admin.`;
  }
  if (maxIdle !== null && (body.idle_seconds ?? 0) > maxIdle) {
    return `Idle timeout (seconds) ${body.idle_seconds} is above the maximum of ${maxIdle} set by a Super Admin.`;
  }
  return null;
};

const toSpec = (name: string, body: Partial<SandboxSpecFields>) =>
  ({
    persistent_storage_size: null,
    run_as_user: 10001,
    run_as_group: 10001,
    fs_group: 10001,
    fuse_s3_mount: null,
    ...body,
    name,
    source: "db",
    is_private: true,
  }) as SandboxSpec;

export const ORG_SANDBOX_SPECS_HANDLERS = [
  http.get(LIMITS, () => HttpResponse.json(limits)),

  http.put(LIMITS, async ({ request }) => {
    limits = (await request.json()) as OrgSandboxSpecLimits;
    return HttpResponse.json(limits);
  }),

  http.get(BASE, () => HttpResponse.json({ configs: orgSandboxSpecs, limits })),

  http.post(BASE, async ({ request }) => {
    const { name, ...body } = (await request.json()) as CreateSandboxSpecParams;
    if (orgSandboxSpecs.some((spec) => spec.name === name)) {
      return HttpResponse.json(
        { detail: `Sandbox spec "${name}" already exists` },
        { status: 409 },
      );
    }
    const error = limitError(body);
    if (error) {
      return HttpResponse.json({ detail: error }, { status: 422 });
    }
    const created = toSpec(name, body);
    orgSandboxSpecs = [...orgSandboxSpecs, created];
    return HttpResponse.json(created, { status: 201 });
  }),

  http.put(`${BASE}/:name`, async ({ params, request }) => {
    const body = (await request.json()) as Partial<SandboxSpecFields>;
    const name = String(params.name);
    if (!orgSandboxSpecs.some((spec) => spec.name === name)) {
      return HttpResponse.json(
        { detail: `Sandbox spec "${name}" not found` },
        { status: 404 },
      );
    }
    const error = limitError(body);
    if (error) {
      return HttpResponse.json({ detail: error }, { status: 422 });
    }
    const updated = toSpec(name, body);
    orgSandboxSpecs = orgSandboxSpecs.map((spec) =>
      spec.name === name ? updated : spec,
    );
    return HttpResponse.json(updated);
  }),

  http.delete(`${BASE}/:name`, ({ params }) => {
    orgSandboxSpecs = orgSandboxSpecs.filter(
      (spec) => spec.name !== String(params.name),
    );
    return new HttpResponse(null, { status: 204 });
  }),
];
