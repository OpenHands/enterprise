import React from "react";
import { useTranslation } from "react-i18next";
import { Lock } from "lucide-react";
import {
  AuditEvent,
  AuditEventChange,
} from "#/api/organization-service/audit-events.api";
import { formatDateTime } from "#/components/features/admin-dashboard/usage-dashboard-utils";
import { AuditEventDrawer } from "#/components/features/audit-log/audit-event-drawer";
import { BrandButton } from "#/components/features/settings/brand-button";
import { HorizontalScrollFade } from "#/components/shared/horizontal-scroll-fade";
import {
  useAuditEvents,
  useAuditLogRetention,
} from "#/hooks/query/use-audit-events";
import { useMe } from "#/hooks/query/use-me";
import { useOrgTypeAndAccess } from "#/hooks/use-org-type-and-access";
import { I18nKey } from "#/i18n/declaration";
import { Typography } from "#/ui/typography";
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

// The page renders its own header: the shared one takes its title from the
// nav, which has no Audit Log item for a user who cannot view it.
export const handle = { hideTitle: true };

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
  "org.budget.updated": I18nKey.AUDIT_LOG$ACTION_ORG_BUDGET_UPDATED,
  "org.budget.override.set": I18nKey.AUDIT_LOG$ACTION_ORG_BUDGET_OVERRIDE_SET,
  "org.budget.override.removed":
    I18nKey.AUDIT_LOG$ACTION_ORG_BUDGET_OVERRIDE_REMOVED,
  "auth.login.succeeded": I18nKey.AUDIT_LOG$ACTION_AUTH_LOGIN_SUCCEEDED,
  "auth.login.failed": I18nKey.AUDIT_LOG$ACTION_AUTH_LOGIN_FAILED,
  "auth.logout": I18nKey.AUDIT_LOG$ACTION_AUTH_LOGOUT,
  "auth.password.set": I18nKey.AUDIT_LOG$ACTION_AUTH_PASSWORD_SET,
  "user.created": I18nKey.AUDIT_LOG$ACTION_USER_CREATED,
  "user.enabled": I18nKey.AUDIT_LOG$ACTION_USER_ENABLED,
  "user.disabled": I18nKey.AUDIT_LOG$ACTION_USER_DISABLED,
  "user.deleted": I18nKey.AUDIT_LOG$ACTION_USER_DELETED,
  "user.signup_link.created": I18nKey.AUDIT_LOG$ACTION_USER_SIGNUP_LINK_CREATED,
  "instance.super_admin.granted": I18nKey.AUDIT_LOG$ACTION_SUPER_ADMIN_GRANTED,
  "instance.super_admin.revoked": I18nKey.AUDIT_LOG$ACTION_SUPER_ADMIN_REVOKED,
  "org.status_changed": I18nKey.AUDIT_LOG$ACTION_ORG_STATUS_CHANGED,
  "org.member.added": I18nKey.AUDIT_LOG$ACTION_ORG_MEMBER_ADDED,
  "org.member.status_changed":
    I18nKey.AUDIT_LOG$ACTION_ORG_MEMBER_STATUS_CHANGED,
  "instance.auth_provider.created":
    I18nKey.AUDIT_LOG$ACTION_AUTH_PROVIDER_CREATED,
  "instance.auth_provider.updated":
    I18nKey.AUDIT_LOG$ACTION_AUTH_PROVIDER_UPDATED,
  "instance.auth_provider.deleted":
    I18nKey.AUDIT_LOG$ACTION_AUTH_PROVIDER_DELETED,
  "instance.auth_provider.user_link.updated":
    I18nKey.AUDIT_LOG$ACTION_AUTH_PROVIDER_USER_LINK_UPDATED,
  "instance.license.saved": I18nKey.AUDIT_LOG$ACTION_LICENSE_SAVED,
  "instance.settings.updated":
    I18nKey.AUDIT_LOG$ACTION_INSTANCE_SETTINGS_UPDATED,
  "instance.feature_flag.created":
    I18nKey.AUDIT_LOG$ACTION_FEATURE_FLAG_CREATED,
  "instance.feature_flag.updated":
    I18nKey.AUDIT_LOG$ACTION_FEATURE_FLAG_UPDATED,
  "instance.feature_flag.deleted":
    I18nKey.AUDIT_LOG$ACTION_FEATURE_FLAG_DELETED,
  "instance.feature_flag.rule.added":
    I18nKey.AUDIT_LOG$ACTION_FEATURE_FLAG_RULE_ADDED,
  "instance.feature_flag.rule.removed":
    I18nKey.AUDIT_LOG$ACTION_FEATURE_FLAG_RULE_REMOVED,
};

const cellClassName = cn(
  settingsListTableCellClassName,
  "truncate text-content-2",
);

function AuditEventRow({
  event,
  onSelect,
}: {
  event: AuditEvent;
  onSelect: () => void;
}) {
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
    <tr
      data-testid="audit-event-row"
      tabIndex={0}
      className={cn(settingsListTableRowClassName, "cursor-pointer")}
      onClick={onSelect}
      onKeyDown={(e) => {
        if (e.key === "Enter") onSelect();
      }}
    >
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
        {event.outcome !== "success" && (
          <span
            data-testid="audit-event-outcome"
            className="mt-1 inline-block rounded-md bg-red-500/15 px-2 py-0.5 text-xs font-medium text-red-400 capitalize"
          >
            {event.outcome}
          </span>
        )}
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

/** Shown in place of the events to a user who may not view them. */
function AuditLogNoAccess() {
  const { t } = useTranslation();
  const { selectedOrg } = useOrgTypeAndAccess();

  return (
    <div
      data-testid="audit-log-no-access"
      className={cn(
        settingsListContainerClassName,
        "flex flex-col items-center justify-center gap-2 p-8 text-center",
      )}
    >
      <Lock className="size-6 text-muted" aria-hidden />
      <h3 className="text-lg font-medium text-content-2">
        {t(I18nKey.AUDIT_LOG$NO_ACCESS_TITLE)}
      </h3>
      <p className="max-w-md text-sm text-muted">
        {t(I18nKey.AUDIT_LOG$NO_ACCESS_DESCRIPTION, {
          orgName: selectedOrg?.name ?? "",
        })}
      </p>
    </div>
  );
}

/** The organization's events, newest first. A row opens the whole event. */
function AuditLogEvents() {
  const { t } = useTranslation();
  const [selectedEvent, setSelectedEvent] = React.useState<AuditEvent | null>(
    null,
  );
  const {
    data,
    isLoading,
    isError,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
  } = useAuditEvents();
  const { data: retention } = useAuditLogRetention();

  const events = data?.pages.flatMap((page) => page.items) ?? [];
  const selectedActionLabel =
    selectedEvent && ACTION_LABELS[selectedEvent.action];

  return (
    <div data-testid="audit-log-settings" className="flex flex-col gap-4">
      {retention && (
        <p data-testid="audit-log-retention" className="text-sm text-muted">
          {t(I18nKey.AUDIT_LOG$RETENTION, { days: retention.retention_days })}
        </p>
      )}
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
                  <AuditEventRow
                    key={event.event_id}
                    event={event}
                    onSelect={() => setSelectedEvent(event)}
                  />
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

      {selectedEvent && (
        <AuditEventDrawer
          event={selectedEvent}
          title={
            selectedActionLabel ? t(selectedActionLabel) : selectedEvent.action
          }
          onClose={() => setSelectedEvent(null)}
        />
      )}
    </div>
  );
}

/** Org admin page: who changed what in this organization, newest first. */
export default function AuditLogScreen() {
  const { t } = useTranslation();
  const { data: me } = useMe();
  // `/me` permissions are what the backend enforces.
  const hasNoAccess = !!me && !me.permissions?.includes("view_audit_log");

  return (
    <div className="flex flex-col gap-6">
      <header className="space-y-1">
        <Typography.H2>{t(I18nKey.SETTINGS$NAV_AUDIT_LOG)}</Typography.H2>
        <p
          data-testid="settings-page-subtitle"
          className="text-sm leading-5 text-muted"
        >
          {t(I18nKey.SETTINGS$PAGE_AUDIT_LOG_SUBLINE)}
        </p>
      </header>
      {hasNoAccess ? <AuditLogNoAccess /> : <AuditLogEvents />}
    </div>
  );
}
