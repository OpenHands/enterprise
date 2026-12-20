import React from "react";
import { useTranslation } from "react-i18next";
import { InfiniteData, UseInfiniteQueryResult } from "@tanstack/react-query";
import { SearchX } from "lucide-react";
import {
  AuditEvent,
  AuditEventChange,
  AuditEventPage,
} from "#/api/organization-service/audit-events.api";
import { formatDateTime } from "#/components/features/admin-dashboard/usage-dashboard-utils";
import { AuditEventDrawer } from "#/components/features/audit-log/audit-event-drawer";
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

const COLUMNS = [
  { label: I18nKey.AUDIT_LOG$COLUMN_TIME, className: "w-[22%]" },
  { label: I18nKey.AUDIT_LOG$COLUMN_ACTOR, className: "w-[21%]" },
  { label: I18nKey.AUDIT_LOG$COLUMN_ACTION, className: "w-[24%]" },
  { label: I18nKey.AUDIT_LOG$COLUMN_TARGET, className: "w-[19%]" },
  { label: I18nKey.AUDIT_LOG$COLUMN_IP_ADDRESS, className: "w-[14%]" },
];

/** The same columns with the organization, for the instance-wide log. */
const COLUMNS_WITH_ORGANIZATION = [
  { label: I18nKey.AUDIT_LOG$COLUMN_TIME, className: "w-[17%]" },
  { label: I18nKey.AUDIT_LOG$COLUMN_ACTOR, className: "w-[19%]" },
  { label: I18nKey.AUDIT_LOG$COLUMN_ACTION, className: "w-[22%]" },
  { label: I18nKey.AUDIT_LOG$COLUMN_TARGET, className: "w-[16%]" },
  { label: I18nKey.AUDIT_LOG$COLUMN_ORGANIZATION, className: "w-[14%]" },
  { label: I18nKey.AUDIT_LOG$COLUMN_IP_ADDRESS, className: "w-[12%]" },
];

/** Labels of the actions this list knows; any other action shows its raw name. */
export const ACTION_LABELS: Record<string, I18nKey> = {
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
  "instance.proxy_allowlist.created":
    I18nKey.AUDIT_LOG$ACTION_PROXY_ALLOWLIST_CREATED,
  "instance.proxy_allowlist.updated":
    I18nKey.AUDIT_LOG$ACTION_PROXY_ALLOWLIST_UPDATED,
  "instance.proxy_allowlist.deleted":
    I18nKey.AUDIT_LOG$ACTION_PROXY_ALLOWLIST_DELETED,
  "instance.audit_log_retention.updated":
    I18nKey.AUDIT_LOG$ACTION_AUDIT_LOG_RETENTION_UPDATED,
  "user.created": I18nKey.AUDIT_LOG$ACTION_USER_CREATED,
  "user.updated": I18nKey.AUDIT_LOG$ACTION_USER_UPDATED,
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
  "instance.sandbox_spec.created":
    I18nKey.AUDIT_LOG$ACTION_SANDBOX_SPEC_CREATED,
  "instance.sandbox_spec.updated":
    I18nKey.AUDIT_LOG$ACTION_SANDBOX_SPEC_UPDATED,
  "instance.sandbox_spec.deleted":
    I18nKey.AUDIT_LOG$ACTION_SANDBOX_SPEC_DELETED,
  "instance.sandbox_spec.access.updated":
    I18nKey.AUDIT_LOG$ACTION_SANDBOX_SPEC_ACCESS_UPDATED,
  "instance.model.created": I18nKey.AUDIT_LOG$ACTION_MODEL_CREATED,
  "instance.model.updated": I18nKey.AUDIT_LOG$ACTION_MODEL_UPDATED,
  "instance.model.deleted": I18nKey.AUDIT_LOG$ACTION_MODEL_DELETED,
  "integration.workspace.linked":
    I18nKey.AUDIT_LOG$ACTION_INTEGRATION_WORKSPACE_LINKED,
  "integration.workspace.updated":
    I18nKey.AUDIT_LOG$ACTION_INTEGRATION_WORKSPACE_UPDATED,
  "integration.workspace.unlinked":
    I18nKey.AUDIT_LOG$ACTION_INTEGRATION_WORKSPACE_UNLINKED,
  "integration.webhook.installed":
    I18nKey.AUDIT_LOG$ACTION_INTEGRATION_WEBHOOK_INSTALLED,
  "integration.webhook.updated":
    I18nKey.AUDIT_LOG$ACTION_INTEGRATION_WEBHOOK_UPDATED,
  "integration.webhook.removed":
    I18nKey.AUDIT_LOG$ACTION_INTEGRATION_WEBHOOK_REMOVED,
  "external_agent.grant.created":
    I18nKey.AUDIT_LOG$ACTION_EXTERNAL_AGENT_GRANT_CREATED,
  "external_agent.grant.revoked":
    I18nKey.AUDIT_LOG$ACTION_EXTERNAL_AGENT_GRANT_REVOKED,
  "external_agent.grants.revoked_all":
    I18nKey.AUDIT_LOG$ACTION_EXTERNAL_AGENT_GRANTS_REVOKED_ALL,
  "audit_log.exported": I18nKey.AUDIT_LOG$ACTION_AUDIT_LOG_EXPORTED,
  "automation.created": I18nKey.AUDIT_LOG$ACTION_AUTOMATION_CREATED,
  "automation.updated": I18nKey.AUDIT_LOG$ACTION_AUTOMATION_UPDATED,
  "automation.enabled": I18nKey.AUDIT_LOG$ACTION_AUTOMATION_ENABLED,
  "automation.disabled": I18nKey.AUDIT_LOG$ACTION_AUTOMATION_DISABLED,
  "automation.deleted": I18nKey.AUDIT_LOG$ACTION_AUTOMATION_DELETED,
  "automation.run_as_changed":
    I18nKey.AUDIT_LOG$ACTION_AUTOMATION_RUN_AS_CHANGED,
};

/** Labels of the actors that are not a person or a service account. */
const ACTOR_TYPE_LABELS: Record<string, I18nKey> = {
  anonymous: I18nKey.AUDIT_LOG$ACTOR_NOT_SIGNED_IN,
  system: I18nKey.AUDIT_LOG$ACTOR_SYSTEM,
  git_sync: I18nKey.AUDIT_LOG$ACTOR_GIT_SYNC,
};

const cellClassName = cn(
  settingsListTableCellClassName,
  "truncate text-content-2",
);

function AuditEventRow({
  event,
  showOrganization,
  onSelect,
}: {
  event: AuditEvent;
  showOrganization: boolean;
  onSelect: () => void;
}) {
  const { t } = useTranslation();

  // The server returns old and new only for fields that may be shown.
  const describeChange = (change: AuditEventChange) =>
    "new" in change
      ? `${change.field}: ${String(change.old ?? "")} → ${String(change.new ?? "")}`
      : t(I18nKey.AUDIT_LOG$FIELD_CHANGED, { field: change.field });

  const actionLabel = ACTION_LABELS[event.action];
  const action = actionLabel ? t(actionLabel) : event.action;
  const changeSummary = event.changes.map(describeChange).join(" · ");
  // A sign-in changes nothing: its summary is the identity provider and, when
  // the sign-in was refused, the reason. An export changes nothing either: its
  // summary is the file format and the filters it used.
  const summary =
    changeSummary ||
    [
      event.metadata.identity_provider,
      event.metadata.reason,
      event.metadata.format,
      ...Object.entries(event.metadata.filters ?? {}).map(
        ([name, value]) => `${name}: ${String(value)}`,
      ),
    ]
      .filter((value) => typeof value === "string")
      .join(" · ");
  // A refused sign-in has no actor, and neither has a change that the
  // automation service or Git Sync made by itself.
  const actorTypeLabel = ACTOR_TYPE_LABELS[event.actor_type];
  const actor = actorTypeLabel ? t(actorTypeLabel) : (event.actor_email ?? "-");
  // A deleted organization keeps the name it had; one with no name shows its id.
  const organization = event.org_name ?? event.org_id;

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
            {event.actor_role === "superadmin"
              ? t(I18nKey.ORG$ROLE_SUPERADMIN)
              : event.actor_role}
          </div>
        )}
      </td>
      <td className={settingsListTableCellClassName}>
        <div className="truncate text-content-2" title={action}>
          {action}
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
      {showOrganization && (
        <td className={cellClassName} title={organization ?? undefined}>
          {event.org_id ? (
            organization
          ) : (
            <span
              data-testid="audit-event-instance"
              className="rounded-md border border-[var(--oh-border)] px-2 py-0.5 text-xs font-medium"
            >
              {t(I18nKey.AUDIT_LOG$INSTANCE)}
            </span>
          )}
        </td>
      )}
      <td className={cellClassName}>{event.ip ?? "-"}</td>
    </tr>
  );
}

interface AuditEventListProps {
  /** The pages loaded so far, from either audit events hook. */
  query: UseInfiniteQueryResult<InfiniteData<AuditEventPage>, Error>;
  /** Add the Organization column, for a list that spans organizations. */
  showOrganization?: boolean;
  /** Set while filters narrow the list: an empty list then offers to clear them. */
  onClearFilters?: () => void;
}

/** Audit events, newest first. A row opens the whole event. */
export function AuditEventList({
  query,
  showOrganization = false,
  onClearFilters,
}: AuditEventListProps) {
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
  } = query;

  const columns = showOrganization ? COLUMNS_WITH_ORGANIZATION : COLUMNS;
  const events = data?.pages.flatMap((page) => page.items) ?? [];
  const selectedActionLabel =
    selectedEvent && ACTION_LABELS[selectedEvent.action];

  return (
    <>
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

        {data && events.length === 0 && !onClearFilters && (
          <div
            data-testid="audit-log-empty"
            className="flex items-center justify-center p-8 text-muted"
          >
            {t(I18nKey.AUDIT_LOG$EMPTY)}
          </div>
        )}

        {data && events.length === 0 && onClearFilters && (
          <div
            data-testid="audit-log-no-match"
            className="flex flex-col items-center justify-center gap-2 p-8 text-center"
          >
            <SearchX className="size-6 text-muted" aria-hidden />
            <h3 className="text-lg font-medium text-content-2">
              {t(I18nKey.AUDIT_LOG$NO_MATCH_TITLE)}
            </h3>
            <p className="max-w-md text-sm text-muted">
              {t(I18nKey.AUDIT_LOG$NO_MATCH_DESCRIPTION)}
            </p>
            <BrandButton
              testId="audit-log-clear-filters"
              type="button"
              variant="secondary"
              className="mt-2"
              onClick={onClearFilters}
            >
              {t(I18nKey.AUDIT_LOG$CLEAR_FILTERS)}
            </BrandButton>
          </div>
        )}

        {events.length > 0 && (
          <HorizontalScrollFade>
            <table
              className="w-full table-fixed"
              style={settingsListTableMinWidthStyle(columns.length + 1)}
            >
              <thead className={settingsListTableHeadClassName}>
                <tr>
                  {columns.map((column) => (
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
                    showOrganization={showOrganization}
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
    </>
  );
}
