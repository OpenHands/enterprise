import { openHands } from "../open-hands-axios";
import type {
  CreateSandboxSpecParams,
  UpdateSandboxSpecAccessParams,
  SandboxSpec,
  SandboxSpecAccess,
  SandboxSpecFields,
  SandboxSpecList,
} from "./sandbox-specs.types";

export const sandboxSpecsService = {
  listSandboxSpecs: async () => {
    const { data } = await openHands.get<SandboxSpecList>(
      "/api/admin/warm-runtimes",
    );
    return data.configs;
  },

  createSandboxSpec: async (params: CreateSandboxSpecParams) => {
    const { data } = await openHands.post<SandboxSpec>(
      "/api/admin/warm-runtimes",
      params,
    );
    return data;
  },

  updateSandboxSpec: async ({
    name,
    ...fields
  }: SandboxSpecFields & { name: string }) => {
    const { data } = await openHands.put<SandboxSpec>(
      `/api/admin/warm-runtimes/${encodeURIComponent(name)}`,
      fields,
    );
    return data;
  },

  getSandboxSpecAccess: async (name: string) => {
    const { data } = await openHands.get<SandboxSpecAccess>(
      `/api/admin/warm-runtimes/${encodeURIComponent(name)}/access`,
    );
    return data;
  },

  updateSandboxSpecAccess: async ({
    name,
    ...access
  }: UpdateSandboxSpecAccessParams) => {
    const { data } = await openHands.put<SandboxSpecAccess>(
      `/api/admin/warm-runtimes/${encodeURIComponent(name)}/access`,
      access,
    );
    return data;
  },

  deleteSandboxSpec: async ({ name }: { name: string }) => {
    await openHands.delete(
      `/api/admin/warm-runtimes/${encodeURIComponent(name)}`,
    );
  },
};
