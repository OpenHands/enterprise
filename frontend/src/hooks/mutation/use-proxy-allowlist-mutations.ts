import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import type { AxiosError } from "axios";
import { proxyAllowlistService } from "#/api/proxy-allowlist-service/proxy-allowlist-service.api";
import type { ProxyAllowlistEntryFields } from "#/api/proxy-allowlist-service/proxy-allowlist.types";
import { PROXY_ALLOWLIST_QUERY_KEY } from "#/hooks/query/use-super-admin-proxy-allowlist";
import { I18nKey } from "#/i18n/declaration";
import {
  displayErrorToast,
  displaySuccessToast,
} from "#/utils/custom-toast-handlers";
import { retrieveAxiosErrorMessage } from "#/utils/retrieve-axios-error-message";

function useAllowlistMutation<Variables>(
  mutationFn: (variables: Variables) => Promise<unknown>,
  successKey: I18nKey,
  errorKey: I18nKey,
) {
  const queryClient = useQueryClient();
  const { t } = useTranslation();

  return useMutation({
    mutationFn,
    onSuccess: async () => {
      displaySuccessToast(t(successKey));
      await queryClient.invalidateQueries({
        queryKey: PROXY_ALLOWLIST_QUERY_KEY,
      });
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error as AxiosError) || t(errorKey),
      );
    },
  });
}

export const useCreateProxyAllowlistEntry = () =>
  useAllowlistMutation(
    (fields: ProxyAllowlistEntryFields) =>
      proxyAllowlistService.createEntry(fields),
    I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_CREATE_SUCCESS,
    I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_CREATE_ERROR,
  );

export const useUpdateProxyAllowlistEntry = () =>
  useAllowlistMutation(
    (fields: ProxyAllowlistEntryFields & { id: number }) =>
      proxyAllowlistService.updateEntry(fields),
    I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_UPDATE_SUCCESS,
    I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_UPDATE_ERROR,
  );

export const useDeleteProxyAllowlistEntry = () =>
  useAllowlistMutation(
    (variables: { id: number }) => proxyAllowlistService.deleteEntry(variables),
    I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_DELETE_SUCCESS,
    I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_DELETE_ERROR,
  );
