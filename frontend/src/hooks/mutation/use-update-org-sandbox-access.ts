import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  type SandboxAccessUpdate,
  orgSandboxAccessService,
} from "#/api/sandbox-specs-service/org-sandbox-access-service.api";
import { useSelectedOrganizationId } from "#/context/use-selected-organization";
import { ORG_SANDBOX_ACCESS_QUERY_KEY } from "#/hooks/query/use-org-sandbox-access";
import { I18nKey } from "#/i18n/declaration";
import {
  displayErrorToast,
  displaySuccessToast,
} from "#/utils/custom-toast-handlers";
import { retrieveAxiosErrorMessage } from "#/utils/retrieve-axios-error-message";

/**
 * Saves the allowed specs and the default together. The error toast carries
 * the API's message, which names the spec it refused, so the global one is
 * off (`disableToast`).
 */
export const useUpdateOrgSandboxAccess = () => {
  const queryClient = useQueryClient();
  const { organizationId } = useSelectedOrganizationId();
  const { t } = useTranslation();

  return useMutation({
    mutationFn: (update: SandboxAccessUpdate) => {
      if (!organizationId) {
        throw new Error("Organization ID is required");
      }
      return orgSandboxAccessService.update(organizationId, update);
    },
    onSuccess: (access) => {
      queryClient.setQueryData(
        [ORG_SANDBOX_ACCESS_QUERY_KEY, organizationId],
        access,
      );
      displaySuccessToast(t(I18nKey.ORG_SANDBOX_ACCESS$SAVED));
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) || t(I18nKey.ERROR$GENERIC),
      );
    },
    onSettled: () => {
      // New Chat, Agent Profiles and Manage Org list the allowed specs, and
      // the org carries the default.
      queryClient.invalidateQueries({ queryKey: ["sandbox-specs"] });
      queryClient.invalidateQueries({ queryKey: ["organizations"] });
    },
    meta: { disableToast: true },
  });
};
