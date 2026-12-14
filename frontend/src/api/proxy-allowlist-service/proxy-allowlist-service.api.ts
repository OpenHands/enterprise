import { openHands } from "../open-hands-axios";
import {
  listQuery,
  type SuperAdminListParams,
  type SuperAdminPage,
} from "../super-admin-service/super-admin-service.api";
import type {
  ProxyAllowlistEntry,
  ProxyAllowlistEntryFields,
} from "./proxy-allowlist.types";

const BASE = "/api/admin/proxy-allowlist";

export const proxyAllowlistService = {
  listEntries: async (params: SuperAdminListParams = {}) => {
    const { data } = await openHands.get<SuperAdminPage<ProxyAllowlistEntry>>(
      `${BASE}?${listQuery(params)}`,
    );
    return data;
  },

  createEntry: async (fields: ProxyAllowlistEntryFields) => {
    const { data } = await openHands.post<ProxyAllowlistEntry>(BASE, fields);
    return data;
  },

  updateEntry: async ({
    id,
    ...fields
  }: ProxyAllowlistEntryFields & { id: number }) => {
    const { data } = await openHands.put<ProxyAllowlistEntry>(
      `${BASE}/${id}`,
      fields,
    );
    return data;
  },

  deleteEntry: async ({ id }: { id: number }) => {
    await openHands.delete(`${BASE}/${id}`);
  },
};
