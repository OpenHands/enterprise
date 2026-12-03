import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  type OrgSandboxSpecLimits,
  orgSandboxSpecsService,
} from "#/api/sandbox-specs-service/org-sandbox-specs-service.api";
import type { CreateSandboxSpecParams } from "#/api/sandbox-specs-service/sandbox-specs.types";
import { useSelectedOrganizationId } from "#/context/use-selected-organization";
import {
  ORG_SANDBOX_SPEC_LIMITS_QUERY_KEY,
  ORG_SANDBOX_SPECS_QUERY_KEY,
} from "#/hooks/query/use-org-sandbox-specs";
import { I18nKey } from "#/i18n/declaration";
import {
  displayErrorToast,
  displaySuccessToast,
} from "#/utils/custom-toast-handlers";
import { retrieveAxiosErrorMessage } from "#/utils/retrieve-axios-error-message";

/**
 * Shared plumbing of the org sandbox spec mutations: needs the selected org,
 * toasts the result and refreshes the list. The error toast carries the API's
 * message, which names the limit a refused spec is over, so the global one is
 * off (`disableToast`).
 */
function useOrgSandboxSpecMutation<TVariables>(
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
    onSettled: () => {
      queryClient.invalidateQueries({
        queryKey: [ORG_SANDBOX_SPECS_QUERY_KEY, organizationId],
      });
      // The pickers on the other settings pages list these specs too.
      queryClient.invalidateQueries({ queryKey: ["sandbox-specs"] });
    },
    meta: { disableToast: true },
  });
}

export const useCreateOrgSandboxSpec = () =>
  useOrgSandboxSpecMutation(
    (orgId, params: CreateSandboxSpecParams) =>
      orgSandboxSpecsService.create(orgId, params),
    I18nKey.SUPER_ADMIN$SANDBOX_SPEC_CREATE_SUCCESS,
  );

export const useUpdateOrgSandboxSpec = () =>
  useOrgSandboxSpecMutation(
    (orgId, params: CreateSandboxSpecParams) =>
      orgSandboxSpecsService.update(orgId, params),
    I18nKey.SUPER_ADMIN$SANDBOX_SPEC_UPDATE_SUCCESS,
  );

export const useDeleteOrgSandboxSpec = () =>
  useOrgSandboxSpecMutation(
    (orgId, { name }: { name: string }) =>
      orgSandboxSpecsService.delete(orgId, name),
    I18nKey.SUPER_ADMIN$SANDBOX_SPEC_DELETE_SUCCESS,
  );

/** Saves the limits a Super Admin sets on the specs Org Admins manage. */
export const useUpdateOrgSandboxSpecLimits = () => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();

  return useMutation({
    mutationFn: (limits: OrgSandboxSpecLimits) =>
      orgSandboxSpecsService.updateLimits(limits),
    onSuccess: (limits) => {
      queryClient.setQueryData(ORG_SANDBOX_SPEC_LIMITS_QUERY_KEY, limits);
      displaySuccessToast(t(I18nKey.SUPER_ADMIN$ORG_SANDBOX_SPEC_LIMITS_SAVED));
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) || t(I18nKey.ERROR$GENERIC),
      );
    },
    meta: { disableToast: true },
  });
};
