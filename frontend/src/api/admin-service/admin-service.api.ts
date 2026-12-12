import { openHands } from "../open-hands-axios";
import {
  AdminFeatureFlag,
  AdminUserPage,
  GitLabRelayTargets,
} from "./admin.types";

/**
 * Admin Service API - instance-wide, super-admin-only endpoints that are
 * not scoped to any single organization (``/api/admin/*``, distinct from
 * ``/api/admin/super-admins`` wrapped by ``superAdminService``).
 */
export const adminService = {
  /** Whether the current user holds the instance-level super-admin role. */
  getMySuperAdminStatus: async (): Promise<boolean> => {
    const { data } = await openHands.get<{ is_super_admin: boolean }>(
      "/api/admin/super-admins/me",
    );
    return data.is_super_admin;
  },

  /**
   * List every user on the instance, regardless of organization. Powers
   * the org-members page's "All Users" view, shown to a super admin when
   * their Personal Workspace is selected.
   */
  getAllUsers: async ({
    page = 1,
    limit = 10,
    email,
  }: {
    page?: number;
    limit?: number;
    email?: string;
  }): Promise<AdminUserPage> => {
    const params = new URLSearchParams();
    const offset = (page - 1) * limit;
    params.set("page_id", String(offset));
    params.set("limit", String(limit));
    if (email) {
      params.set("email", email);
    }

    const { data } = await openHands.get<AdminUserPage>(
      `/api/admin/users?${params.toString()}`,
    );
    return data;
  },

  getAllUsersCount: async ({ email }: { email?: string }): Promise<number> => {
    const params = new URLSearchParams();
    if (email) {
      params.set("email", email);
    }

    const { data } = await openHands.get<number>(
      `/api/admin/users/count?${params.toString()}`,
    );
    return data;
  },

  /**
   * Permanently delete a user account -- in every organization it belongs
   * to, not just one -- via the instance-wide "Remove" action in the "All
   * Users" view.
   */
  deleteUser: async (userId: string): Promise<void> => {
    await openHands.delete(`/api/admin/users/${userId}`);
  },

  createFeatureFlag: async (flag: {
    key: string;
    description?: string;
    enabled: boolean;
  }): Promise<AdminFeatureFlag> => {
    const { data } = await openHands.post<AdminFeatureFlag>(
      "/api/admin/feature-flags",
      flag,
    );
    return data;
  },

  /** Answers 404 when the flag has no database row yet. */
  updateFeatureFlag: async (
    key: string,
    update: { enabled: boolean },
  ): Promise<AdminFeatureFlag> => {
    const { data } = await openHands.patch<AdminFeatureFlag>(
      `/api/admin/feature-flags/${encodeURIComponent(key)}`,
      update,
    );
    return data;
  },

  /** The GitLab HTTPS Relay switch and the organizations it is enabled for. */
  getGitLabRelayTargets: async (): Promise<GitLabRelayTargets> => {
    const { data } = await openHands.get<GitLabRelayTargets>(
      "/api/admin/gitlab-relay/organizations",
    );
    return data;
  },

  /** Enables GitLab HTTPS Relay for one organization. Idempotent. */
  includeGitLabRelayOrg: async (orgId: string): Promise<GitLabRelayTargets> => {
    const { data } = await openHands.put<GitLabRelayTargets>(
      `/api/admin/gitlab-relay/organizations/${encodeURIComponent(orgId)}`,
    );
    return data;
  },

  /** Stops GitLab HTTPS Relay for one organization. Idempotent. */
  excludeGitLabRelayOrg: async (orgId: string): Promise<GitLabRelayTargets> => {
    const { data } = await openHands.delete<GitLabRelayTargets>(
      `/api/admin/gitlab-relay/organizations/${encodeURIComponent(orgId)}`,
    );
    return data;
  },
};
