import React from "react";
import { useTranslation } from "react-i18next";
import { BrandButton } from "#/components/features/settings/brand-button";
import {
  EXTERNAL_AGENT_CLIENTS,
  externalAgentSetupCommand,
} from "#/components/features/settings/external-agents/external-agent-clients";
import { ExternalAgentGrantsTable } from "#/components/features/settings/external-agents/external-agent-grants-table";
import { useRevokeExternalAgentGrant } from "#/hooks/mutation/use-external-agents-mutations";
import {
  useExternalAgentGrants,
  useExternalAgents,
} from "#/hooks/query/use-external-agents";
import { I18nKey } from "#/i18n/declaration";
import { Typography } from "#/ui/typography";

function CopyableValue({
  testId,
  label,
  value,
}: {
  testId: string;
  label: string;
  value: string;
}) {
  const { t } = useTranslation();
  const [copied, setCopied] = React.useState(false);

  const copy = async () => {
    await navigator.clipboard.writeText(value);
    setCopied(true);
    setTimeout(() => setCopied(false), 1500);
  };

  return (
    <div className="flex flex-col gap-1">
      <span className="text-xs text-[var(--oh-muted)]">{label}</span>
      <div className="flex items-center gap-2">
        <code
          data-testid={testId}
          className="flex-1 select-all break-all rounded-lg border border-[var(--oh-border)] bg-base-secondary p-2 text-xs"
        >
          {value}
        </code>
        <BrandButton
          type="button"
          variant="secondary"
          className="min-w-16"
          onClick={copy}
        >
          {copied ? t(I18nKey.BUTTON$COPIED) : t(I18nKey.BUTTON$COPY)}
        </BrandButton>
      </div>
    </div>
  );
}

/** Personal page: how to connect Claude Code, Codex or ChatGPT to OpenHands, and which agents are connected. */
export default function ConnectAgentsScreen() {
  const { t } = useTranslation();
  const { data: policy } = useExternalAgents();
  const { data: grantPage } = useExternalAgentGrants({
    scope: "mine",
    limit: 100,
  });
  const grants = grantPage?.items ?? [];
  const revokeGrant = useRevokeExternalAgentGrant();

  if (!policy) return null;
  const mcpUrl = policy.mcp_url;
  if (!mcpUrl) {
    return (
      <p
        data-testid="connect-agents-not-configured"
        className="text-sm text-muted"
      >
        {t(I18nKey.EXTERNAL_AGENTS$NOT_CONFIGURED)}
      </p>
    );
  }
  const clients = EXTERNAL_AGENT_CLIENTS.filter((client) =>
    policy.clients.includes(client.id),
  );

  return (
    <div data-testid="connect-agents" className="flex flex-col gap-8">
      <section className="flex flex-col gap-4">
        <p className="text-sm text-muted">
          {t(I18nKey.EXTERNAL_AGENTS$USER_INTRO)}
        </p>
        <CopyableValue
          testId="connect-agents-url"
          label={t(I18nKey.EXTERNAL_AGENTS$CONNECTION_URL)}
          value={mcpUrl}
        />
        {clients.map((client) => {
          const command = externalAgentSetupCommand(client.id, mcpUrl);
          return (
            <div
              key={client.id}
              data-testid={`connect-agents-${client.id}`}
              className="flex flex-col gap-2"
            >
              <Typography.H3>{client.name}</Typography.H3>
              {command ? (
                <CopyableValue
                  testId={`connect-agents-${client.id}-command`}
                  label={t(I18nKey.EXTERNAL_AGENTS$RUN_COMMAND)}
                  value={command}
                />
              ) : (
                <p className="text-sm text-muted">
                  {t(I18nKey.EXTERNAL_AGENTS$CHATGPT_STEPS)}
                </p>
              )}
            </div>
          );
        })}
        <p className="text-xs text-[var(--oh-muted)]">
          {t(I18nKey.EXTERNAL_AGENTS$SIGN_IN_NOTE)}
        </p>
      </section>

      <section className="flex flex-col gap-3">
        <Typography.H3>{t(I18nKey.EXTERNAL_AGENTS$YOUR_AGENTS)}</Typography.H3>
        {grants.length === 0 ? (
          <p className="text-sm text-muted">
            {t(I18nKey.EXTERNAL_AGENTS$NONE_CONNECTED_YOU)}
          </p>
        ) : (
          <ExternalAgentGrantsTable
            testId="connect-agents-grants"
            grants={grants}
            showUser={false}
            isRevoking={revokeGrant.isPending}
            onRevoke={(grant) => revokeGrant.mutate(grant.id)}
          />
        )}
      </section>
    </div>
  );
}
