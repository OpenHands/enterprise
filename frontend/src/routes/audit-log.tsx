import React from "react";
import { useTranslation } from "react-i18next";
import { Lock } from "lucide-react";
import { AuditEventExportMenu } from "#/components/features/audit-log/audit-event-export-menu";
import { AuditEventFilterBar } from "#/components/features/audit-log/audit-event-filter-bar";
import { AuditEventList } from "#/components/features/audit-log/audit-event-list";
import { SecretHistorySummary } from "#/components/features/audit-log/secret-history-summary";
import { useSelectedOrganizationId } from "#/context/use-selected-organization";
import {
  useAuditEvents,
  useAuditLogRetention,
} from "#/hooks/query/use-audit-events";
import { useMe } from "#/hooks/query/use-me";
import { useOrganizationMembers } from "#/hooks/query/use-organization-members";
import { useAuditEventFilters } from "#/hooks/use-audit-event-filters";
import { useDebounce } from "#/hooks/use-debounce";
import { useOrgTypeAndAccess } from "#/hooks/use-org-type-and-access";
import { I18nKey } from "#/i18n/declaration";
import { Typography } from "#/ui/typography";
import { settingsListContainerClassName } from "#/utils/settings-list-classes";
import { cn } from "#/utils/utils";

// The page renders its own header: the shared one takes its title from the
// nav, which has no Audit Log item for a user who cannot view it.
export const handle = { hideTitle: true };

const ACTOR_OPTIONS_LIMIT = 20;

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

/** The organization's events, newest first, and how long they are kept. */
function AuditLogEvents() {
  const { t } = useTranslation();
  const { filters, hasFilters, clearFilters } = useAuditEventFilters();
  const query = useAuditEvents(filters);
  const { data: retention } = useAuditLogRetention();
  // The Actor filter offers the organization's members, looked up as typed.
  const [actorSearch, setActorSearch] = React.useState("");
  const { data: members } = useOrganizationMembers({
    limit: ACTOR_OPTIONS_LIMIT,
    email: useDebounce(actorSearch.trim(), 300),
  });

  return (
    <div data-testid="audit-log-settings" className="flex flex-col gap-4">
      {retention && (
        <p data-testid="audit-log-retention" className="text-sm text-muted">
          {t(I18nKey.AUDIT_LOG$RETENTION, { days: retention.retention_days })}
        </p>
      )}
      <AuditEventFilterBar
        actorEmails={(members?.items ?? []).map((member) => member.email)}
        onActorSearchChange={setActorSearch}
      />
      {filters.secret_history && (
        <SecretHistorySummary name={filters.secret_history} />
      )}
      <AuditEventList
        query={query}
        onClearFilters={hasFilters ? clearFilters : undefined}
      />
    </div>
  );
}

/** Org admin page: who changed what in this organization, newest first. */
export default function AuditLogScreen() {
  const { t } = useTranslation();
  const { data: me } = useMe();
  const { organizationId } = useSelectedOrganizationId();
  // `/me` permissions are what the backend enforces.
  const hasNoAccess = !!me && !me.permissions?.includes("view_audit_log");

  return (
    <div className="flex flex-col gap-6">
      <div className="flex items-start justify-between gap-4">
        <header className="min-w-0 space-y-1">
          <Typography.H2>{t(I18nKey.SETTINGS$NAV_AUDIT_LOG)}</Typography.H2>
          <p
            data-testid="settings-page-subtitle"
            className="text-sm leading-5 text-muted"
          >
            {t(I18nKey.SETTINGS$PAGE_AUDIT_LOG_SUBLINE)}
          </p>
        </header>
        {!hasNoAccess && organizationId && (
          <AuditEventExportMenu orgId={organizationId} />
        )}
      </div>
      {hasNoAccess ? <AuditLogNoAccess /> : <AuditLogEvents />}
    </div>
  );
}
