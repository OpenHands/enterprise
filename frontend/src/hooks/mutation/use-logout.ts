import { useMutation, useQueryClient } from "@tanstack/react-query";
import { usePostHog } from "posthog-js/react";
import AuthService from "#/api/auth-service/auth-service.api";
import { clearLoginData } from "#/utils/local-storage";
import { buildSignedOutLoginUrl } from "#/utils/signed-out-login";
import { LOGOUT_MUTATION_KEY, SETTINGS_QUERY_KEYS } from "../query/query-keys";
import { useConfig } from "../query/use-config";

export interface LogoutVariables {
  /**
   * The person chose to sign out (an app menu, or the invitation email
   * mismatch dialog), as opposed to automatic credential recovery. With
   * OAuth v2 login this lands on a signed-out confirmation instead of
   * reloading, because a reload sends `/login` straight back to a single
   * login provider that still has a session, signing the person back in.
   */
  userInitiated?: boolean;
}

export const useLogout = () => {
  const posthog = usePostHog();
  const queryClient = useQueryClient();
  const { data: config } = useConfig();

  return useMutation<void, Error, LogoutVariables | void>({
    mutationKey: LOGOUT_MUTATION_KEY,
    onMutate: () => queryClient.cancelQueries(),
    mutationFn: () => AuthService.logout(config?.app_mode ?? "oss"),
    onSuccess: async (_data, variables) => {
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

      const showSignedOut =
        !!variables?.userInitiated &&
        config?.app_mode === "saas" &&
        !!config?.feature_flags?.enable_oauth_v2_login;

      if (showSignedOut) {
        const { pathname, search } = window.location;
        window.location.assign(buildSignedOutLoginUrl(`${pathname}${search}`));
        return;
      }

      window.location.reload();
    },
  });
};
