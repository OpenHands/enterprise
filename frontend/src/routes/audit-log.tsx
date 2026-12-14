import { useTranslation } from "react-i18next";
import {
  AuditEvent,
  AuditEventChange,
} from "#/api/organization-service/audit-events.api";
import { formatDateTime } from "#/components/features/admin-dashboard/usage-dashboard-utils";
import { BrandButton } from "#/components/features/settings/brand-button";
import { HorizontalScrollFade } from "#/components/shared/horizontal-scroll-fade";
import { useAuditEvents } from "#/hooks/query/use-audit-events";
import { I18nKey } from "#/i18n/declaration";
import { createPermissionGuard } from "#/utils/org/permission-guard";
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

export const clientLoader = createPermissionGuard("view_audit_log");

const COLUMNS = [
  { label: I18nKey.AUDIT_LOG$COLUMN_TIME, className: "w-[22%]" },
  { label: I18nKey.AUDIT_LOG$COLUMN_ACTOR, className: "w-[21%]" },
  { label: I18nKey.AUDIT_LOG$COLUMN_ACTION, className: "w-[24%]" },
  { label: I18nKey.AUDIT_LOG$COLUMN_TARGET, className: "w-[19%]" },
  { label: I18nKey.AUDIT_LOG$COLUMN_IP_ADDRESS, className: "w-[14%]" },
];

/** Labels of the actions this page knows; any other action shows its raw name. */
const ACTION_LABELS: Record<string, I18nKey> = {
  "org.secret.created": I18nKey.AUDIT_LOG$ACTION_ORG_SECRET_CREATED,
  "org.secret.updated": I18nKey.AUDIT_LOG$ACTION_ORG_SECRET_UPDATED,
  "org.secret.value_replaced":
    I18nKey.AUDIT_LOG$ACTION_ORG_SECRET_VALUE_REPLACED,
  "org.secret.deleted": I18nKey.AUDIT_LOG$ACTION_ORG_SECRET_DELETED,
  "api_key.created": I18nKey.AUDIT_LOG$ACTION_API_KEY_CREATED,
  "api_key.deleted": I18nKey.AUDIT_LOG$ACTION_API_KEY_DELETED,
  "llm_key.rotated": I18nKey.AUDIT_LOG$ACTION_LLM_KEY_ROTATED,
  "service_account.created": I18nKey.AUDIT_LOG$ACTION_SERVICE_ACCOUNT_CREATED,
  "service_account.renamed": I18nKey.AUDIT_LOG$ACTION_SERVICE_ACCOUNT_RENAMED,
  "service_account.disabled": I18nKey.AUDIT_LOG$ACTION_SERVICE_ACCOUNT_DISABLED,
  "service_account.enabled": I18nKey.AUDIT_LOG$ACTION_SERVICE_ACCOUNT_ENABLED,
  "service_account.deleted": I18nKey.AUDIT_LOG$ACTION_SERVICE_ACCOUNT_DELETED,
  "service_account.secret.set":
    I18nKey.AUDIT_LOG$ACTION_SERVICE_ACCOUNT_SECRET_SET,
  "service_account.secret.deleted":
    I18nKey.AUDIT_LOG$ACTION_SERVICE_ACCOUNT_SECRET_DELETED,
  "service_account.git_connection.set":
    I18nKey.AUDIT_LOG$ACTION_SERVICE_ACCOUNT_GIT_CONNECTION_SET,
  "service_account.git_connection.deleted":
    I18nKey.AUDIT_LOG$ACTION_SERVICE_ACCOUNT_GIT_CONNECTION_DELETED,
};

const cellClassName = cn(
  settingsListTableCellClassName,
  "truncate text-content-2",
);

function AuditEventRow({ event }: { event: AuditEvent }) {
  const { t } = useTranslation();

  // The server returns old and new only for fields that may be shown.
  const describeChange = (change: AuditEventChange) =>
    "new" in change
      ? `${change.field}: ${String(change.old ?? "")} → ${String(change.new ?? "")}`
      : t(I18nKey.AUDIT_LOG$FIELD_CHANGED, { field: change.field });

  const actionLabel = ACTION_LABELS[event.action];
  const changeSummary = event.changes.map(describeChange).join(" · ");

  return (
    <tr data-testid="audit-event-row" className={settingsListTableRowClassName}>
      <td className={cellClassName} title={event.occurred_at}>
        {formatDateTime(event.occurred_at)}
      </td>
      <td className={settingsListTableCellClassName}>
        <div
          className="truncate text-content-2"
          title={event.actor_email ?? undefined}
        >
          {event.actor_email ?? "-"}
        </div>
        {event.actor_role && (
          <div className="text-xs text-muted capitalize">
            {event.actor_role}
          </div>
        )}
      </td>
      <td className={settingsListTableCellClassName}>
        <div className="truncate text-content-2">
          {actionLabel ? t(actionLabel) : event.action}
        </div>
        {changeSummary && (
          <div className="truncate text-xs text-muted" title={changeSummary}>
            {changeSummary}
          </div>
        )}
      </td>
      <td className={cellClassName} title={event.target_name ?? undefined}>
        {event.target_name ?? "-"}
      </td>
      <td className={cellClassName}>{event.ip ?? "-"}</td>
    </tr>
  );
}

/** Org admin page: who changed what in this organization, newest first. */
export default function AuditLogScreen() {
  const { t } = useTranslation();
  const {
    data,
    isLoading,
    isError,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
  } = useAuditEvents();

  const events = data?.pages.flatMap((page) => page.items) ?? [];

  return (
    <div data-testid="audit-log-settings" className="flex flex-col gap-4">
      <div
        className={cn(
          settingsListContainerClassName,
          settingsListScrollFadeFromClassName,
        )}
      >
        {isLoading && (
          <div className="flex items-center justify-center p-8 text-muted">
            {t(I18nKey.HOME$LOADING)}
          </div>
        )}

        {isError && (
          <div
            data-testid="audit-log-error"
            className="flex items-center justify-center p-8 text-muted"
          >
            {t(I18nKey.AUDIT_LOG$LOAD_ERROR)}
          </div>
        )}

        {data && events.length === 0 && (
          <div
            data-testid="audit-log-empty"
            className="flex items-center justify-center p-8 text-muted"
          >
            {t(I18nKey.AUDIT_LOG$EMPTY)}
          </div>
        )}

        {events.length > 0 && (
          <HorizontalScrollFade>
            <table
              className="w-full table-fixed"
              style={settingsListTableMinWidthStyle(COLUMNS.length + 1)}
            >
              <thead className={settingsListTableHeadClassName}>
                <tr>
                  {COLUMNS.map((column) => (
                    <th
                      key={column.label}
                      className={cn(
                        settingsListTableHeaderCellClassName,
                        column.className,
                      )}
                    >
                      {t(column.label)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {events.map((event) => (
                  <AuditEventRow key={event.event_id} event={event} />
                ))}
              </tbody>
            </table>
          </HorizontalScrollFade>
        )}
      </div>

      {hasNextPage && (
        <BrandButton
          testId="audit-log-load-more"
          type="button"
          variant="secondary"
          className="self-end"
          isDisabled={isFetchingNextPage}
          onClick={() => fetchNextPage()}
        >
          {t(I18nKey.AUDIT_LOG$LOAD_MORE)}
        </BrandButton>
      )}
    </div>
  );
}
