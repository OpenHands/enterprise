import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { trainingLicenseService } from "#/api/training-license-service/training-license-service.api";
import { TRAINING_LICENSE_QUERY_KEY } from "#/hooks/query/use-training-license";
import { I18nKey } from "#/i18n/declaration";
import { displayErrorToast } from "#/utils/custom-toast-handlers";

export const useUpdateTrainingLicense = () => {
  const queryClient = useQueryClient();
  const { t } = useTranslation();

  return useMutation({
    mutationFn: trainingLicenseService.update,
    onSuccess: (status) => {
      queryClient.setQueryData(TRAINING_LICENSE_QUERY_KEY, status);
      queryClient.invalidateQueries({ queryKey: ["user", "balance"] });
    },
    onError: () => {
      queryClient.invalidateQueries({ queryKey: TRAINING_LICENSE_QUERY_KEY });
      displayErrorToast(t(I18nKey.ERROR$GENERIC));
    },
  });
};
