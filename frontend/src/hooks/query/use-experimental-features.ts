import { useQuery } from "@tanstack/react-query";
import ExperimentalFeaturesService from "#/api/experimental-features-service/experimental-features-service.api";
import { useIsAuthed } from "./use-is-authed";

export const EXPERIMENTAL_FEATURES_QUERY_KEY = ["experimental-features"];

export function useExperimentalFeatures() {
  const { data: userIsAuthenticated } = useIsAuthed();

  return useQuery({
    queryKey: EXPERIMENTAL_FEATURES_QUERY_KEY,
    queryFn: ExperimentalFeaturesService.listFeatures,
    enabled: !!userIsAuthenticated,
    meta: { disableToast: true },
  });
}
