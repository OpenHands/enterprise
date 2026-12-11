import { http, HttpResponse } from "msw";
import type {
  SandboxAccess,
  SandboxAccessUpdate,
} from "#/api/sandbox-specs-service/org-sandbox-access-service.api";

const PATH = "/api/organizations/:orgId/sandbox-access";

/**
 * The OHE-4441 seed: three specs granted to the org, none excluded until an
 * Org Admin saves. Another org's private spec is never listed.
 */
const GRANTED = [
  { id: "standard", display_name: "Standard", cpu: "2", memory: "4Gi" },
  { id: "build-tools", display_name: "Build Tools", cpu: "4", memory: "8Gi" },
  {
    id: "data-science",
    display_name: "Data Science",
    cpu: "8",
    memory: "32Gi",
  },
];

let allowed: string[] | null = null;
let defaultName: string | null = "standard";

const access = (): SandboxAccess => ({
  restricted: allowed !== null,
  default_sandbox_spec_name: defaultName,
  specs: GRANTED.map((spec) => ({
    ...spec,
    allowed: allowed === null || allowed.includes(spec.id),
    is_default: spec.id === defaultName,
  })),
});

const refuse = (detail: string) =>
  HttpResponse.json({ detail }, { status: 422 });

export const ORG_SANDBOX_ACCESS_HANDLERS = [
  http.get(PATH, () => HttpResponse.json(access())),

  http.put(PATH, async ({ request }) => {
    const body = (await request.json()) as SandboxAccessUpdate;
    const names = body.allowed_sandbox_spec_names;
    const known = new Set(GRANTED.map((spec) => spec.id));
    const unknown = [
      ...(names ?? []),
      ...(body.default_sandbox_spec_name
        ? [body.default_sandbox_spec_name]
        : []),
    ].filter((name) => !known.has(name));
    if (unknown.length > 0) {
      return refuse(
        `Sandbox specs not available to this organization: ${unknown.join(", ")}`,
      );
    }
    if (names !== null && names.length === 0) {
      return refuse("Allow at least one sandbox spec.");
    }
    if (
      names !== null &&
      (!body.default_sandbox_spec_name ||
        !names.includes(body.default_sandbox_spec_name))
    ) {
      return refuse("Choose a default sandbox spec from the allowed ones.");
    }
    allowed = names;
    defaultName = body.default_sandbox_spec_name;
    return HttpResponse.json(access());
  }),
];
