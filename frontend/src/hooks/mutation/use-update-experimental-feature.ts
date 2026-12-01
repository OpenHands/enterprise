import { useMutation, useQueryClient } from "@tanstack/react-query";
import ExperimentalFeaturesService, {
  ExperimentalFeature,
} from "#/api/experimental-features-service/experimental-features-service.api";
import { EXPERIMENTAL_FEATURES_QUERY_KEY } from "../query/use-experimental-features";

export function useUpdateExperimentalFeature() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ key, enabled }: { key: string; enabled: boolean }) =>
      ExperimentalFeaturesService.updateFeature(key, enabled),
    onSuccess: (updated) => {
      queryClient.setQueryData<ExperimentalFeature[]>(
        EXPERIMENTAL_FEATURES_QUERY_KEY,
        (features) =>
          features?.map((feature) =>
            feature.key === updated.key ? updated : feature,
          ),
      );
    },
    meta: { disableToast: true },
  });
}
