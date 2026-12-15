import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { licenseService } from "#/api/license-service/license-service.api";
import { LICENSE_QUERY_KEYS } from "#/hooks/query/use-license-status";
import { I18nKey } from "#/i18n/declaration";
import {
  displayErrorToast,
  displaySuccessToast,
} from "#/utils/custom-toast-handlers";
import { retrieveAxiosErrorMessage } from "#/utils/retrieve-axios-error-message";

/** Checks the license with Customer Center now, instead of at the next check. */
export const useRefreshLicense = () => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();

  return useMutation({
    mutationFn: licenseService.refreshLicense,
    onSuccess: (data) => {
      queryClient.setQueryData(LICENSE_QUERY_KEYS.configured, data);
      queryClient.invalidateQueries({ queryKey: LICENSE_QUERY_KEYS.status });
      queryClient.invalidateQueries({ queryKey: LICENSE_QUERY_KEYS.usage });
      if (data.last_check_succeeded === false) {
        displayErrorToast(t(I18nKey.LICENSE$REFRESH_FAILED));
      } else if (data.last_check_recorded === false) {
        displayErrorToast(t(I18nKey.LICENSE$REFRESH_NOT_SAVED));
      } else {
        displaySuccessToast(t(I18nKey.LICENSE$REFRESHED));
      }
    },
    onError: (error) => {
      displayErrorToast(
        retrieveAxiosErrorMessage(error) || t(I18nKey.LICENSE$REFRESH_ERROR),
      );
    },
    meta: { disableToast: true },
  });
};
