import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  serviceAccountsService,
  ServiceAccountGitConnectionUpsert,
} from "#/api/organization-service/service-accounts.api";
import { useSelectedOrganizationId } from "#/context/use-selected-organization";
import { serviceAccountGitConnectionQueryKey } from "#/hooks/query/use-service-account-git-connection";
import { I18nKey } from "#/i18n/declaration";
import {
  displayErrorToast,
  displaySuccessToast,
} from "#/utils/custom-toast-handlers";
import { retrieveAxiosErrorMessage } from "#/utils/retrieve-axios-error-message";

const useGitConnectionMutation = <TVariables>(
  saId: string,
  mutationFn: (orgId: string, variables: TVariables) => Promise<unknown>,
  successMessage: I18nKey,
) => {
  const queryClient = useQueryClient();
  const { organizationId } = useSelectedOrganizationId();
  const { t } = useTranslation();

  return useMutation({
    mutationFn: (variables: TVariables) => {
      if (!organizationId) throw new Error("Organization ID is required");
      return mutationFn(organizationId, variables);
    },
    onSuccess: () => {
      displaySuccessToast(t(successMessage));
      queryClient.invalidateQueries({
        queryKey: serviceAccountGitConnectionQueryKey(organizationId, saId),
      });
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) || t(I18nKey.ERROR$GENERIC),
      );
    },
    meta: { disableToast: true },
    // The variables hold the private key or token: drop them as soon as no
    // component observes the mutation, instead of after the default 5 minutes.
    gcTime: 0,
  });
};

export const usePutServiceAccountGitConnection = (saId: string) =>
  useGitConnectionMutation(
    saId,
    (orgId, body: ServiceAccountGitConnectionUpsert) =>
      serviceAccountsService.putGitConnection(orgId, saId, body),
    I18nKey.SERVICE_ACCOUNTS$GIT_CONNECTION_SAVED,
  );

export const useDeleteServiceAccountGitConnection = (saId: string) =>
  useGitConnectionMutation(
    saId,
    (orgId) => serviceAccountsService.deleteGitConnection(orgId, saId),
    I18nKey.SERVICE_ACCOUNTS$GIT_CONNECTION_DELETED,
  );
