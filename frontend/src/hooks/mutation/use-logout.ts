import { useMutation, useQueryClient } from "@tanstack/react-query";
import { usePostHog } from "posthog-js/react";
import AuthService from "#/api/auth-service/auth-service.api";
import { clearLoginData } from "#/utils/local-storage";
import {
  buildSignedOutLoginUrl,
  setSignedOutLogin,
} from "#/utils/signed-out-login";
import { LOGOUT_MUTATION_KEY, SETTINGS_QUERY_KEYS } from "../query/query-keys";
import { useConfig } from "../query/use-config";

export const useLogout = () => {
  const posthog = usePostHog();
  const queryClient = useQueryClient();
  const { data: config } = useConfig();

  return useMutation({
    mutationKey: LOGOUT_MUTATION_KEY,
    onMutate: () => queryClient.cancelQueries(),
    mutationFn: () => AuthService.logout(config?.app_mode ?? "oss"),
    onSuccess: async () => {
      const showSignedOut =
        config?.app_mode === "saas" &&
        !!config.feature_flags?.enable_oauth_v2_login;

      // Set this before clearing the old login method, which other tabs watch.
      if (showSignedOut) setSignedOutLogin(true);

      await queryClient.cancelQueries();
      queryClient.removeQueries({ queryKey: ["tasks"] });
      queryClient.removeQueries({ queryKey: SETTINGS_QUERY_KEYS.all });
      queryClient.removeQueries({ queryKey: ["user"] });
      queryClient.removeQueries({ queryKey: ["secrets"] });

      // Clear login method and Agent Canvas's active backend from storage
      if (config?.app_mode === "saas") {
        clearLoginData();
      }

      posthog.reset();

      if (showSignedOut) {
        const { pathname, search } = window.location;
        window.location.replace(buildSignedOutLoginUrl(`${pathname}${search}`));
        return;
      }

      window.location.reload();
    },
  });
};
