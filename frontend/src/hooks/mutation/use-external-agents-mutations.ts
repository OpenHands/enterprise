import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  externalAgentsService,
  type ExternalAgentsPolicy,
} from "#/api/organization-service/external-agents.api";
import { useSelectedOrganizationId } from "#/context/use-selected-organization";
import { EXTERNAL_AGENTS_QUERY_KEY } from "#/hooks/query/use-external-agents";
import { I18nKey } from "#/i18n/declaration";
import {
  displayErrorToast,
  displaySuccessToast,
} from "#/utils/custom-toast-handlers";
import { retrieveAxiosErrorMessage } from "#/utils/retrieve-axios-error-message";

/** Shared plumbing: needs the selected org, toasts the result, refreshes the data. */
function useExternalAgentsMutation<TVariables>(
  mutate: (orgId: string, variables: TVariables) => Promise<unknown>,
  successMessage: I18nKey,
) {
  const queryClient = useQueryClient();
  const { organizationId } = useSelectedOrganizationId();
  const { t } = useTranslation();

  return useMutation({
    mutationFn: (variables: TVariables) => {
      if (!organizationId) {
        throw new Error("Organization ID is required");
      }
      return mutate(organizationId, variables);
    },
    onSuccess: () => displaySuccessToast(t(successMessage)),
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) || t(I18nKey.ERROR$GENERIC),
      );
    },
    onSettled: () =>
      queryClient.invalidateQueries({
        queryKey: [EXTERNAL_AGENTS_QUERY_KEY, organizationId],
      }),
    meta: { disableToast: true },
  });
}

export const useUpdateExternalAgentsPolicy = () =>
  useExternalAgentsMutation(
    (orgId, policy: ExternalAgentsPolicy) =>
      externalAgentsService.update(orgId, policy),
    I18nKey.EXTERNAL_AGENTS$SAVED,
  );

export const useRevokeExternalAgentGrant = () =>
  useExternalAgentsMutation(
    (orgId, grantId: string) =>
      externalAgentsService.revokeGrant(orgId, grantId),
    I18nKey.EXTERNAL_AGENTS$REVOKED,
  );

export const useRevokeAllExternalAgentGrants = () =>
  useExternalAgentsMutation<void>(
    (orgId) => externalAgentsService.revokeAllGrants(orgId),
    I18nKey.EXTERNAL_AGENTS$REVOKED,
  );
