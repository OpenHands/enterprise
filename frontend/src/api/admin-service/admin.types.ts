/** A single instance user, for the "All Users" admin view. */
export interface AdminUser {
  user_id: string;
  email: string | null;
  is_super_admin: boolean;
}

export interface AdminUserPage {
  items: AdminUser[];
  current_page: number;
  per_page: number;
}

/** A database feature flag (``/api/admin/feature-flags``). */
export interface AdminFeatureFlag {
  key: string;
  description: string | null;
  enabled: boolean;
}

/** The GitLab HTTPS Relay switch and its organizations (``/api/admin/gitlab-relay``). */
export interface GitLabRelayTargets {
  enabled: boolean;
  org_ids: string[];
}
