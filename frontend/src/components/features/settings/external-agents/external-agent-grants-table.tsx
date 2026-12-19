import { useTranslation } from "react-i18next";
import type { ExternalAgentGrant } from "#/api/organization-service/external-agents.api";
import { BrandButton } from "#/components/features/settings/brand-button";
import { HorizontalScrollFade } from "#/components/shared/horizontal-scroll-fade";
import { I18nKey } from "#/i18n/declaration";
import {
  settingsListContainerClassName,
  settingsListScrollFadeFromClassName,
  settingsListTableCellClassName,
  settingsListTableHeadClassName,
  settingsListTableHeaderCellClassName,
  settingsListTableMinWidthStyle,
  settingsListTableRowClassName,
} from "#/utils/settings-list-classes";
import { cn } from "#/utils/utils";
import { externalAgentClientName } from "./external-agent-clients";

interface ExternalAgentGrantsTableProps {
  testId: string;
  grants: ExternalAgentGrant[];
  /** Adds a User column, for the admin view of everyone's grants. */
  showUser: boolean;
  isRevoking: boolean;
  onRevoke: (grant: ExternalAgentGrant) => void;
}

const formatDate = (iso: string) => iso.slice(0, 10);

/** A list of connected external agents with a Revoke button on each row. */
export function ExternalAgentGrantsTable({
  testId,
  grants,
  showUser,
  isRevoking,
  onRevoke,
}: ExternalAgentGrantsTableProps) {
  const { t } = useTranslation();

  return (
    <div
      data-testid={testId}
      className={cn(
        settingsListContainerClassName,
        settingsListScrollFadeFromClassName,
      )}
    >
      <HorizontalScrollFade>
        <table
          className="w-full table-fixed"
          style={settingsListTableMinWidthStyle(showUser ? 4 : 3)}
        >
          <thead className={settingsListTableHeadClassName}>
            <tr>
              {showUser ? (
                <th className={settingsListTableHeaderCellClassName}>
                  {t(I18nKey.EXTERNAL_AGENTS$COL_USER)}
                </th>
              ) : null}
              <th className={settingsListTableHeaderCellClassName}>
                {t(I18nKey.EXTERNAL_AGENTS$COL_AGENT)}
              </th>
              <th className={settingsListTableHeaderCellClassName}>
                {t(I18nKey.EXTERNAL_AGENTS$COL_LAST_USED)}
              </th>
              <th className={cn(settingsListTableHeaderCellClassName, "w-28")}>
                <span className="sr-only">
                  {t(I18nKey.EXTERNAL_AGENTS$REVOKE)}
                </span>
              </th>
            </tr>
          </thead>
          <tbody>
            {grants.map((grant) => (
              <tr
                key={grant.id}
                data-testid="external-agent-grant"
                className={settingsListTableRowClassName}
              >
                {showUser ? (
                  <td
                    className={cn(settingsListTableCellClassName, "truncate")}
                  >
                    {grant.user_email}
                  </td>
                ) : null}
                <td className={settingsListTableCellClassName}>
                  {externalAgentClientName(grant.client_id)}
                </td>
                <td className={settingsListTableCellClassName}>
                  {grant.last_used_at
                    ? formatDate(grant.last_used_at)
                    : t(I18nKey.EXTERNAL_AGENTS$NEVER_USED)}
                </td>
                <td
                  className={cn(settingsListTableCellClassName, "text-right")}
                >
                  <BrandButton
                    type="button"
                    variant="ghost-danger"
                    testId={`external-agent-revoke-${grant.id}`}
                    isDisabled={isRevoking}
                    ariaLabel={t(I18nKey.EXTERNAL_AGENTS$REVOKE_LABEL, {
                      agent: externalAgentClientName(grant.client_id),
                    })}
                    onClick={() => onRevoke(grant)}
                  >
                    {t(I18nKey.EXTERNAL_AGENTS$REVOKE)}
                  </BrandButton>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </HorizontalScrollFade>
    </div>
  );
}
