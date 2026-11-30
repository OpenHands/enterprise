import { openHands } from "../open-hands-axios";

/** One Experimental switch, as listed by ``GET /api/v1/settings/experimental``. */
export interface ExperimentalFeature {
  key: string;
  label: string;
  description: string;
  enabled: boolean;
}

class ExperimentalFeaturesService {
  static async listFeatures(): Promise<ExperimentalFeature[]> {
    const { data } = await openHands.get<ExperimentalFeature[]>(
      "/api/v1/settings/experimental",
    );
    return data;
  }

  static async updateFeature(
    key: string,
    enabled: boolean,
  ): Promise<ExperimentalFeature> {
    const { data } = await openHands.patch<ExperimentalFeature>(
      `/api/v1/settings/experimental/${encodeURIComponent(key)}`,
      { enabled },
    );
    return data;
  }
}

export default ExperimentalFeaturesService;
