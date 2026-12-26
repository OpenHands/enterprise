import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { sandboxSpecsService } from "#/api/sandbox-specs-service/sandbox-specs-service.api";
import type {
  CreateSandboxSpecParams,
  UpdateSandboxSpecAccessParams,
  SandboxSpecFields,
} from "#/api/sandbox-specs-service/sandbox-specs.types";
import { SANDBOX_SPECS_QUERY_KEY } from "#/hooks/query/use-super-admin-sandbox-specs";
import { useSandboxSpecProvider } from "#/hooks/use-sandbox-spec-provider";
import { I18nKey } from "#/i18n/declaration";
import {
  displayErrorToast,
  displaySuccessToast,
} from "#/utils/custom-toast-handlers";
import { retrieveAxiosErrorMessage } from "#/utils/retrieve-axios-error-message";

export const useCreateSandboxSpec = () => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();
  const { provider } = useSandboxSpecProvider();

  return useMutation({
    mutationFn: (params: CreateSandboxSpecParams) =>
      sandboxSpecsService.createSandboxSpec({ ...params, provider }),
    onSuccess: async () => {
      displaySuccessToast(t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_CREATE_SUCCESS));
      // Awaited so that the page a create opens already has the new spec.
      await queryClient.invalidateQueries({
        queryKey: SANDBOX_SPECS_QUERY_KEY,
      });
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) ||
          t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_CREATE_ERROR),
      );
    },
  });
};

export const useUpdateSandboxSpec = () => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();
  const { provider } = useSandboxSpecProvider();

  return useMutation({
    mutationFn: (params: SandboxSpecFields & { name: string }) =>
      sandboxSpecsService.updateSandboxSpec({ ...params, provider }),
    onSuccess: () => {
      displaySuccessToast(t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_UPDATE_SUCCESS));
      queryClient.invalidateQueries({ queryKey: SANDBOX_SPECS_QUERY_KEY });
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) ||
          t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_UPDATE_ERROR),
      );
    },
  });
};

export const useDeleteSandboxSpec = () => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();
  const { provider } = useSandboxSpecProvider();

  return useMutation({
    mutationFn: ({ name }: { name: string }) =>
      sandboxSpecsService.deleteSandboxSpec({ name, provider }),
    onSuccess: () => {
      displaySuccessToast(t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_DELETE_SUCCESS));
      queryClient.invalidateQueries({ queryKey: SANDBOX_SPECS_QUERY_KEY });
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) ||
          t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_DELETE_ERROR),
      );
    },
  });
};

export const useUpdateSandboxSpecAccess = () => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();
  const { provider } = useSandboxSpecProvider();

  return useMutation({
    mutationFn: (params: UpdateSandboxSpecAccessParams) =>
      sandboxSpecsService.updateSandboxSpecAccess({ ...params, provider }),
    onSuccess: () => {
      displaySuccessToast(
        t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_PERMISSIONS_SUCCESS),
      );
      queryClient.invalidateQueries({ queryKey: SANDBOX_SPECS_QUERY_KEY });
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) ||
          t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_PERMISSIONS_ERROR),
      );
    },
  });
};

/** Builds an OpenSandbox spec's template again. The spec list shows how it goes. */
export const useRebuildSandboxSpec = () => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();

  return useMutation({
    mutationFn: (name: string) => sandboxSpecsService.rebuildSandboxSpec(name),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: SANDBOX_SPECS_QUERY_KEY }),
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) ||
          t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_REBUILD_ERROR),
      );
    },
  });
};
