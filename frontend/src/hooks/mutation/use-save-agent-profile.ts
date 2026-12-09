import { useMutation, useQueryClient } from "@tanstack/react-query";
import AgentProfilesService, {
  AgentProfileSaveInput,
  AgentProfileScope,
  PersonalAgentProfileSecretsMode,
} from "#/api/agent-profiles-service/agent-profiles-service.api";
import { AGENT_PROFILES_QUERY_KEY } from "#/hooks/query/use-agent-profiles";

interface SaveAgentProfileVariables {
  name: string;
  profile: AgentProfileSaveInput;
  scope: AgentProfileScope;
  /** Only meaningful (and only sent) for ``scope: "personal"`` (OHE-3842). */
  secretsMode?: PersonalAgentProfileSecretsMode | null;
}

export function useSaveAgentProfile() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: async ({
      name,
      profile,
      scope,
      secretsMode,
    }: SaveAgentProfileVariables) => {
      await AgentProfilesService.saveProfile(name, profile, scope, secretsMode);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: [AGENT_PROFILES_QUERY_KEY] });
    },
  });
}
