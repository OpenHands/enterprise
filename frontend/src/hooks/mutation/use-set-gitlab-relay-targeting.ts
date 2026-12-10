import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { adminService } from "#/api/admin-service/admin-service.api";
import { GITLAB_RELAY_TARGETS_QUERY_KEY } from "#/hooks/query/use-gitlab-relay-flag";
import { I18nKey } from "#/i18n/declaration";
import { displayErrorToast } from "#/utils/custom-toast-handlers";
import { retrieveAxiosErrorMessage } from "#/utils/retrieve-axios-error-message";

/**
 * Add or remove one organization. The server edits only that organization's
 * rule and never the instance switch, so concurrent edits of other
 * organizations, or a switch turned off meanwhile, are not overwritten.
 */
const useGitLabRelayOrgEdit = (include: boolean) => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();

  return useMutation({
    mutationFn: (orgId: string) =>
      include
        ? adminService.includeGitLabRelayOrg(orgId)
        : adminService.excludeGitLabRelayOrg(orgId),
    onSuccess: (targets) => {
      queryClient.setQueryData(GITLAB_RELAY_TARGETS_QUERY_KEY, targets);
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) || t(I18nKey.ERROR$GENERIC),
      );
      queryClient.invalidateQueries({
        queryKey: GITLAB_RELAY_TARGETS_QUERY_KEY,
      });
    },
    meta: { disableToast: true },
  });
};

export const useIncludeGitLabRelayOrg = () => useGitLabRelayOrgEdit(true);

export const useExcludeGitLabRelayOrg = () => useGitLabRelayOrgEdit(false);
