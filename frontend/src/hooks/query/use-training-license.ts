import { useQuery } from "@tanstack/react-query";
import { trainingLicenseService } from "#/api/training-license-service/training-license-service.api";
import { useConfig } from "./use-config";

export const TRAINING_LICENSE_QUERY_KEY = ["training-license"] as const;

export const useTrainingLicense = () => {
  const { data: config } = useConfig();

  return useQuery({
    queryKey: TRAINING_LICENSE_QUERY_KEY,
    queryFn: trainingLicenseService.getStatus,
    enabled: config?.app_mode === "saas",
  });
};
