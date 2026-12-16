import { useQuery } from "@tanstack/react-query";
import { SecretsService } from "#/api/secrets-service";
import { useConfig } from "./use-config";
import { useIsAuthed } from "#/hooks/query/use-is-authed";
import { useSelectedOrganizationId } from "#/context/use-selected-organization";

export const SECRET_PROXY_AVAILABILITY_QUERY_KEY = "secret-proxy-availability";

/**
 * Whether the selected organization may save secrets with proxy delivery
 * (OHE-4274). A Super Admin beta: the Instance switch, an explicit
 * organization allowlist and the operator's secret proxy must all be in
 * place. Asked only once the Instance switch is on, and per organization.
 * The server checks the same on every write, so this only decides what the
 * form offers.
 */
export const useSecretProxyAvailability = () => {
  const { data: config } = useConfig();
  const { data: isAuthed } = useIsAuthed();
  const { organizationId } = useSelectedOrganizationId();

  const instanceSwitchOn = config?.feature_flags?.enable_secret_proxy === true;

  const query = useQuery({
    queryKey: [SECRET_PROXY_AVAILABILITY_QUERY_KEY, organizationId],
    queryFn: SecretsService.getSecretProxyAvailability,
    enabled: instanceSwitchOn && !!isAuthed && !!organizationId,
    staleTime: 1000 * 60, // 1 minute
  });

  return instanceSwitchOn && query.data?.available === true;
};
