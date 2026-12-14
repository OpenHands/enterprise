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
  "org.member.role_changed": I18nKey.AUDIT_LOG$ACTION_ORG_MEMBER_ROLE_CHANGED,
  "org.member.removed": I18nKey.AUDIT_LOG$ACTION_ORG_MEMBER_REMOVED,
  "org.member.invited": I18nKey.AUDIT_LOG$ACTION_ORG_MEMBER_INVITED,
  "org.member.joined": I18nKey.AUDIT_LOG$ACTION_ORG_MEMBER_JOINED,
  "org.invitation.revoked": I18nKey.AUDIT_LOG$ACTION_ORG_INVITATION_REVOKED,
  "org.invitation.accepted": I18nKey.AUDIT_LOG$ACTION_ORG_INVITATION_ACCEPTED,
  "user.provisioned": I18nKey.AUDIT_LOG$ACTION_USER_PROVISIONED,
  "org.created": I18nKey.AUDIT_LOG$ACTION_ORG_CREATED,
  "org.updated": I18nKey.AUDIT_LOG$ACTION_ORG_UPDATED,
  "org.deleted": I18nKey.AUDIT_LOG$ACTION_ORG_DELETED,
  "org.git_claim.added": I18nKey.AUDIT_LOG$ACTION_ORG_GIT_CLAIM_ADDED,
  "org.git_claim.removed": I18nKey.AUDIT_LOG$ACTION_ORG_GIT_CLAIM_REMOVED,
  "auth.login.succeeded": I18nKey.AUDIT_LOG$ACTION_AUTH_LOGIN_SUCCEEDED,
  "auth.login.failed": I18nKey.AUDIT_LOG$ACTION_AUTH_LOGIN_FAILED,
  "auth.logout": I18nKey.AUDIT_LOG$ACTION_AUTH_LOGOUT,
  "auth.password.set": I18nKey.AUDIT_LOG$ACTION_AUTH_PASSWORD_SET,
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
  // A sign-in changes nothing: its summary is the identity provider and, when
  // the sign-in was refused, the reason.
  const summary =
    changeSummary ||
    [event.metadata.identity_provider, event.metadata.reason]
      .filter((value) => typeof value === "string")
      .join(" · ");
  // A refused sign-in has no actor.
  const actor =
    event.actor_type === "anonymous"
      ? t(I18nKey.AUDIT_LOG$ACTOR_NOT_SIGNED_IN)
      : (event.actor_email ?? "-");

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
          {actor}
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
        {summary && (
          <div className="truncate text-xs text-muted" title={summary}>
            {summary}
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
