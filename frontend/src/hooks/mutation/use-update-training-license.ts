import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { trainingLicenseService } from "#/api/training-license-service/training-license-service.api";
import { TRAINING_LICENSE_QUERY_KEY } from "#/hooks/query/use-training-license";
import { I18nKey } from "#/i18n/declaration";
import {
  displayErrorToast,
  displaySuccessToast,
} from "#/utils/custom-toast-handlers";

export const useUpdateTrainingLicense = () => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();

  return useMutation({
    mutationFn: trainingLicenseService.update,
    onSuccess: (status, optedIn) => {
      const wasGranted = queryClient.getQueryData<{ credits_granted: boolean }>(
        TRAINING_LICENSE_QUERY_KEY,
      )?.credits_granted;
      queryClient.setQueryData(TRAINING_LICENSE_QUERY_KEY, status);
      queryClient.invalidateQueries({ queryKey: ["user", "balance"] });
      if (optedIn && status.credits_granted && !wasGranted) {
        displaySuccessToast(
          t(I18nKey.TRAINING_LICENSE$CREDITS_ADDED, {
            amount: status.credit_amount,
          }),
        );
      }
    },
    onError: () => {
      displayErrorToast(t(I18nKey.ERROR$GENERIC));
    },
  });
};
