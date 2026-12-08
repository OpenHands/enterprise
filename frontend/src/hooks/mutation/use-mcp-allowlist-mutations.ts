import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import type { AxiosError } from "axios";
import { mcpAllowlistService } from "#/api/mcp-allowlist-service/mcp-allowlist-service.api";
import type { McpAllowlistEntryFields } from "#/api/mcp-allowlist-service/mcp-allowlist.types";
import { MCP_ALLOWLIST_QUERY_KEY } from "#/hooks/query/use-super-admin-mcp-allowlist";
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
        queryKey: MCP_ALLOWLIST_QUERY_KEY,
      });
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error as AxiosError) || t(errorKey),
      );
    },
  });
}

export const useCreateMcpAllowlistEntry = () =>
  useAllowlistMutation(
    (fields: McpAllowlistEntryFields) =>
      mcpAllowlistService.createEntry(fields),
    I18nKey.SUPER_ADMIN$MCP_ALLOWLIST_CREATE_SUCCESS,
    I18nKey.SUPER_ADMIN$MCP_ALLOWLIST_CREATE_ERROR,
  );

export const useUpdateMcpAllowlistEntry = () =>
  useAllowlistMutation(
    (fields: McpAllowlistEntryFields & { id: number }) =>
      mcpAllowlistService.updateEntry(fields),
    I18nKey.SUPER_ADMIN$MCP_ALLOWLIST_UPDATE_SUCCESS,
    I18nKey.SUPER_ADMIN$MCP_ALLOWLIST_UPDATE_ERROR,
  );

export const useDeleteMcpAllowlistEntry = () =>
  useAllowlistMutation(
    (variables: { id: number }) => mcpAllowlistService.deleteEntry(variables),
    I18nKey.SUPER_ADMIN$MCP_ALLOWLIST_DELETE_SUCCESS,
    I18nKey.SUPER_ADMIN$MCP_ALLOWLIST_DELETE_ERROR,
  );
