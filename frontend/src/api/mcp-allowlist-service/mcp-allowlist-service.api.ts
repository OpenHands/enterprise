import { openHands } from "../open-hands-axios";
import {
  listQuery,
  type SuperAdminListParams,
  type SuperAdminPage,
} from "../super-admin-service/super-admin-service.api";
import type {
  McpAllowlistEntry,
  McpAllowlistEntryFields,
} from "./mcp-allowlist.types";

const BASE = "/api/admin/mcp-allowlist";

export const mcpAllowlistService = {
  listEntries: async (params: SuperAdminListParams = {}) => {
    const { data } = await openHands.get<SuperAdminPage<McpAllowlistEntry>>(
      `${BASE}?${listQuery(params)}`,
    );
    return data;
  },

  createEntry: async (fields: McpAllowlistEntryFields) => {
    const { data } = await openHands.post<McpAllowlistEntry>(BASE, fields);
    return data;
  },

  updateEntry: async ({
    id,
    ...fields
  }: McpAllowlistEntryFields & { id: number }) => {
    const { data } = await openHands.put<McpAllowlistEntry>(
      `${BASE}/${id}`,
      fields,
    );
    return data;
  },

  deleteEntry: async ({ id }: { id: number }) => {
    await openHands.delete(`${BASE}/${id}`);
  },
};
