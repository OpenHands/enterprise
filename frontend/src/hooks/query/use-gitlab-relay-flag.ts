import { useQuery } from "@tanstack/react-query";
import { adminService } from "#/api/admin-service/admin-service.api";

/** The database flag that turns brokered GitLab on per organization. */
export const GITLAB_RELAY_FLAG_KEY = "ENABLE_GITLAB_RELAY";

export const GITLAB_RELAY_TARGETS_QUERY_KEY = [
  "super-admin",
  "gitlab-relay",
  "organizations",
] as const;

/** The instance switch and the organizations brokered GitLab is enabled for. */
export const useGitLabRelayTargets = () =>
  useQuery({
    queryKey: GITLAB_RELAY_TARGETS_QUERY_KEY,
    queryFn: () => adminService.getGitLabRelayTargets(),
    meta: { disableToast: true },
  });
