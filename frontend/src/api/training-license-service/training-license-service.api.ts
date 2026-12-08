import { openHands } from "#/api/open-hands-axios";

export interface TrainingLicenseStatus {
  enabled: boolean;
  opted_in: boolean;
  credits_granted: boolean;
  credit_amount: number;
}

export const trainingLicenseService = {
  getStatus: async (): Promise<TrainingLicenseStatus> => {
    const { data } = await openHands.get<TrainingLicenseStatus>(
      "/api/training-license",
    );
    return data;
  },
  update: async (optedIn: boolean): Promise<TrainingLicenseStatus> => {
    const { data } = await openHands.post<TrainingLicenseStatus>(
      "/api/training-license",
      { opted_in: optedIn },
    );
    return data;
  },
};
