import React from "react";
import { useTranslation } from "react-i18next";
import type {
  ExternalAgentClientId,
  ExternalAgentsPolicy,
} from "#/api/organization-service/external-agents.api";
import { BrandButton } from "#/components/features/settings/brand-button";
import { EXTERNAL_AGENT_CLIENTS } from "#/components/features/settings/external-agents/external-agent-clients";
import { OrgExternalAgentGrants } from "#/components/features/settings/external-agents/org-external-agent-grants";
import { SettingsSwitch } from "#/components/features/settings/settings-switch";
import { useUpdateExternalAgentsPolicy } from "#/hooks/mutation/use-external-agents-mutations";
import { useExternalAgents } from "#/hooks/query/use-external-agents";
import { I18nKey } from "#/i18n/declaration";
import { createPermissionGuard } from "#/utils/org/permission-guard";

export const clientLoader = createPermissionGuard("edit_org_settings");

const samePolicy = (a: ExternalAgentsPolicy, b: ExternalAgentsPolicy) =>
  a.enabled === b.enabled &&
  a.clients.length === b.clients.length &&
  a.clients.every((client) => b.clients.includes(client));

/** Org admin page: whether members of this org may connect outside agents, and which. */
export default function ExternalAgentsAdminScreen() {
  const { t } = useTranslation();
  const { data: saved } = useExternalAgents();
  const updatePolicy = useUpdateExternalAgentsPolicy();
  const [draft, setDraft] = React.useState<ExternalAgentsPolicy | null>(null);

  if (!saved) return null;
  const { mcp_url: mcpUrl, ...savedPolicy } = saved;
  const current = draft ?? savedPolicy;
  const isDirty = draft !== null && !samePolicy(draft, savedPolicy);
  const edit = (change: Partial<ExternalAgentsPolicy>) =>
    setDraft({ ...current, ...change });
  const toggleClient = (id: ExternalAgentClientId, on: boolean) =>
    edit({
      clients: on
        ? [...current.clients, id]
        : current.clients.filter((client) => client !== id),
    });

  return (
    <div data-testid="external-agents-admin" className="flex flex-col gap-8">
      {!mcpUrl && (
        <p
          data-testid="external-agents-not-configured"
          className="text-sm text-muted"
        >
          {t(I18nKey.EXTERNAL_AGENTS$NOT_CONFIGURED)}
        </p>
      )}
      <section className="flex flex-col gap-5">
        <div className="flex flex-col gap-1">
          <SettingsSwitch
            testId="external-agents-enabled"
            isToggled={current.enabled}
            onToggle={(enabled) => edit({ enabled })}
          >
            {t(I18nKey.EXTERNAL_AGENTS$ORG_ENABLE)}
          </SettingsSwitch>
          <p className="text-xs text-[var(--oh-muted)]">
            {t(I18nKey.EXTERNAL_AGENTS$ORG_ENABLE_HINT)}
          </p>
        </div>

        <fieldset
          disabled={!current.enabled}
          className="flex flex-col gap-5 disabled:opacity-50"
        >
          <div className="flex flex-col gap-2">
            <legend className="text-sm font-medium">
              {t(I18nKey.EXTERNAL_AGENTS$ALLOWED_AGENTS)}
            </legend>
            {EXTERNAL_AGENT_CLIENTS.map((client) => (
              <label
                key={client.id}
                className="flex w-fit items-center gap-2 text-sm"
              >
                <input
                  type="checkbox"
                  data-testid={`external-agents-client-${client.id}`}
                  className="h-4 w-4 accent-white"
                  checked={current.clients.includes(client.id)}
                  onChange={(event) =>
                    toggleClient(client.id, event.target.checked)
                  }
                />
                {client.name}
              </label>
            ))}
          </div>
        </fieldset>

        <div>
          <BrandButton
            testId="external-agents-save"
            type="button"
            variant="primary"
            isDisabled={!isDirty || updatePolicy.isPending}
            onClick={() =>
              draft &&
              updatePolicy.mutate(draft, { onSuccess: () => setDraft(null) })
            }
          >
            {t(I18nKey.SETTINGS$SAVE_CHANGES)}
          </BrandButton>
        </div>
      </section>

      <OrgExternalAgentGrants />
    </div>
  );
}
