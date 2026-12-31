import { openHands } from "../open-hands-axios";
import type {
  CreateSandboxSpecParams,
  UpdateSandboxSpecAccessParams,
  SandboxProvider,
  SandboxProviderCount,
  SandboxSpec,
  SandboxSpecAccess,
  SandboxSpecBuild,
  SandboxSpecEgressGroups,
  SandboxSpecFields,
  SandboxSpecList,
  SandboxSpecProvider,
  SandboxSpecProviderParam,
  SandboxSpecTest,
} from "./sandbox-specs.types";

export const sandboxSpecsService = {
  listSandboxProviders: async () => {
    const { data } = await openHands.get<{ providers: SandboxProvider[] }>(
      "/api/admin/sandbox-providers",
    );
    return data.providers;
  },

  /** Counts the sandboxes of a provider that gets no new ones. */
  countSandboxes: async (provider: string) => {
    const { data } = await openHands.get<SandboxProviderCount>(
      `/api/admin/sandbox-providers/${encodeURIComponent(provider)}/count`,
    );
    return data;
  },

  listSandboxSpecs: async (provider?: SandboxSpecProvider) => {
    const { data } = await openHands.get<SandboxSpecList>(
      "/api/admin/warm-runtimes",
      { params: { provider } },
    );
    return data;
  },

  getEgressGroups: async () => {
    const { data } = await openHands.get<SandboxSpecEgressGroups>(
      "/api/admin/warm-runtimes/egress-groups",
      { params: { provider: "remote" } },
    );
    return data;
  },

  createSandboxSpec: async ({
    provider,
    ...params
  }: CreateSandboxSpecParams & SandboxSpecProviderParam) => {
    const { data } = await openHands.post<SandboxSpec>(
      "/api/admin/warm-runtimes",
      params,
      { params: { provider } },
    );
    return data;
  },

  updateSandboxSpec: async ({
    name,
    provider,
    ...fields
  }: SandboxSpecFields & { name: string } & SandboxSpecProviderParam) => {
    const { data } = await openHands.put<SandboxSpec>(
      `/api/admin/warm-runtimes/${encodeURIComponent(name)}`,
      fields,
      { params: { provider } },
    );
    return data;
  },

  getSandboxSpecAccess: async (
    name: string,
    provider?: SandboxSpecProvider,
  ) => {
    const { data } = await openHands.get<SandboxSpecAccess>(
      `/api/admin/warm-runtimes/${encodeURIComponent(name)}/access`,
      { params: { provider } },
    );
    return data;
  },

  updateSandboxSpecAccess: async ({
    name,
    provider,
    ...access
  }: UpdateSandboxSpecAccessParams & SandboxSpecProviderParam) => {
    const { data } = await openHands.put<SandboxSpecAccess>(
      `/api/admin/warm-runtimes/${encodeURIComponent(name)}/access`,
      access,
      { params: { provider } },
    );
    return data;
  },

  deleteSandboxSpec: async ({
    name,
    provider,
  }: { name: string } & SandboxSpecProviderParam) => {
    await openHands.delete(
      `/api/admin/warm-runtimes/${encodeURIComponent(name)}`,
      { params: { provider } },
    );
  },

  /** Builds the template of an OpenSandbox spec again. */
  rebuildSandboxSpec: async (name: string) => {
    const { data } = await openHands.post<SandboxSpecBuild>(
      `/api/admin/warm-runtimes/${encodeURIComponent(name)}/build`,
    );
    return data;
  },

  /** Starts a sandbox from the saved spec and returns the id of that test. */
  startSandboxSpecTest: async (name: string) => {
    const { data } = await openHands.post<{ id: string }>(
      `/api/admin/warm-runtimes/${encodeURIComponent(name)}/test`,
    );
    return data.id;
  },

  getSandboxSpecTest: async (name: string, id: string) => {
    const { data } = await openHands.get<SandboxSpecTest>(
      `/api/admin/warm-runtimes/${encodeURIComponent(name)}/test/${id}`,
    );
    return data;
  },

  stopSandboxSpecTest: async ({ name, id }: { name: string; id: string }) => {
    await openHands.delete(
      `/api/admin/warm-runtimes/${encodeURIComponent(name)}/test/${id}`,
    );
  },
};
