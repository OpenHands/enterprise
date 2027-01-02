import React from "react";
import { useTranslation } from "react-i18next";
import { I18nKey } from "#/i18n/declaration";
import { Text, Paragraph } from "#/ui/typography";
import { useGitConversationRouting } from "#/hooks/organizations/use-git-conversation-routing";
import { LoadingSpinner } from "#/components/shared/loading-spinner";
import { OrgModal } from "#/components/shared/modals/org-modal";
import { cn } from "#/utils/utils";
import {
  settingsListContainerClassName,
  settingsListDividerClassName,
} from "#/utils/settings-list-classes";
import { GitOrgRow } from "./git-org-row";

interface GitConversationRoutingProps {
  /**
   * For an install where a claim is optional: list only the Git organizations
   * this organization already claimed, to disconnect them. A disconnected one
   * cannot be claimed again here, so disconnecting asks first.
   */
  existingClaimsOnly?: boolean;
}

export function GitConversationRouting({
  existingClaimsOnly = false,
}: GitConversationRoutingProps) {
  const { t } = useTranslation();
  const { orgs, claimOrg, disconnectOrg, isLoading } =
    useGitConversationRouting(existingClaimsOnly);
  const [orgIdToDisconnect, setOrgIdToDisconnect] = React.useState<
    string | null
  >(null);
  const orgToDisconnect = orgs.find((org) => org.id === orgIdToDisconnect);

  return (
    <div
      data-testid="git-conversation-routing"
      className="flex w-full flex-col gap-4"
    >
      <div className="flex flex-col gap-1">
        <Text className="text-lg font-medium text-white">
          {t(I18nKey.ORG$GIT_CONVERSATION_ROUTING)}
        </Text>

        <Paragraph className="text-sm font-normal leading-5 text-tertiary-light">
          {t(
            existingClaimsOnly
              ? I18nKey.ORG$GIT_CONVERSATION_ROUTING_EXISTING_CLAIMS_DESCRIPTION
              : I18nKey.ORG$GIT_CONVERSATION_ROUTING_DESCRIPTION,
          )}
        </Paragraph>
      </div>

      {isLoading && (
        <div className="flex justify-center py-4">
          <LoadingSpinner size="small" />
        </div>
      )}

      {!isLoading && orgs.length > 0 && (
        <div
          className={cn(
            settingsListContainerClassName,
            settingsListDividerClassName,
          )}
        >
          {orgs.map((org) => (
            <GitOrgRow
              key={org.id}
              org={org}
              onClaim={claimOrg}
              onDisconnect={
                existingClaimsOnly ? setOrgIdToDisconnect : disconnectOrg
              }
            />
          ))}
        </div>
      )}

      {!isLoading && orgs.length === 0 && (
        <Paragraph className="py-4 text-center text-sm text-[var(--oh-muted)]">
          {t(I18nKey.ORG$NO_GIT_ORGANIZATIONS)}
        </Paragraph>
      )}

      {orgToDisconnect && (
        <OrgModal
          testId="disconnect-git-org-confirmation"
          title={t(I18nKey.ORG$DISCONNECT)}
          description={t(I18nKey.ORG$GIT_CLAIM_DISCONNECT_CONFIRMATION, {
            gitOrganization: orgToDisconnect.name,
          })}
          primaryButtonText={t(I18nKey.BUTTON$CONFIRM)}
          secondaryButtonText={t(I18nKey.BUTTON$CANCEL)}
          primaryButtonTestId="confirm-button"
          secondaryButtonTestId="cancel-button"
          onPrimaryClick={() => {
            disconnectOrg(orgToDisconnect.id);
            setOrgIdToDisconnect(null);
          }}
          onClose={() => setOrgIdToDisconnect(null)}
          ariaLabel={t(I18nKey.ORG$DISCONNECT)}
        />
      )}
    </div>
  );
}
