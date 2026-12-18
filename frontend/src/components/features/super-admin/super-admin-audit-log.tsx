import { useState } from "react";
import { Navigate } from "react-router";
import { useTranslation } from "react-i18next";
import { AuditEventExportMenu } from "#/components/features/audit-log/audit-event-export-menu";
import { AuditEventFilterBar } from "#/components/features/audit-log/audit-event-filter-bar";
import { AuditEventList } from "#/components/features/audit-log/audit-event-list";
import { SUPER_ADMIN_PATHS } from "#/constants/super-admin-nav";
import { useInstanceAuditEvents } from "#/hooks/query/use-audit-events";
import { useConfig } from "#/hooks/query/use-config";
import {
  useSuperAdminTeamOrganizations,
  useSuperAdminUsers,
} from "#/hooks/query/use-super-admin";
import {
  AuditFilterParam,
  useAuditEventFilters,
} from "#/hooks/use-audit-event-filters";
import { useDebounce } from "#/hooks/use-debounce";
import { I18nKey } from "#/i18n/declaration";
import { Dropdown } from "#/ui/dropdown/dropdown";
import { formControlFilterTriggerClassName } from "#/utils/form-control-classes";
import { cn } from "#/utils/utils";
import { SuperAdminPageHeader } from "./super-admin-chrome";

const ACTOR_OPTIONS_LIMIT = 20;

type QuickViewFilters = Partial<Record<AuditFilterParam, string>>;

/** Preset filters for common checks, as the URL holds them. One is active at a time. */
const QUICK_VIEWS: {
  id: string;
  label: I18nKey;
  filters: QuickViewFilters;
}[] = [
  {
    id: "instance",
    label: I18nKey.AUDIT_LOG$QUICK_VIEW_INSTANCE,
    filters: { instance_only: "true" },
  },
  {
    id: "failed-sign-ins",
    label: I18nKey.AUDIT_LOG$QUICK_VIEW_FAILED_SIGN_INS,
    filters: { action: "auth.login.failed" },
  },
  {
    id: "super-admin-actions",
    label: I18nKey.AUDIT_LOG$QUICK_VIEW_SUPER_ADMIN_ACTIONS,
    filters: { actor_role: "superadmin" },
  },
];

/** The events of every organization and of the instance, with their filters. */
function SuperAdminAuditLogEvents() {
  const { t } = useTranslation();
  const { params, filters, hasFilters, setFilters, clearFilters } =
    useAuditEventFilters();
  const { data: organizations, isLoading: isLoadingOrganizations } =
    useSuperAdminTeamOrganizations();
  // The Actor filter offers the users of the instance, looked up as typed.
  const [actorSearch, setActorSearch] = useState("");
  const debouncedActorSearch = useDebounce(actorSearch.trim(), 300);
  const { data: users } = useSuperAdminUsers({
    limit: ACTOR_OPTIONS_LIMIT,
    q: debouncedActorSearch || undefined,
  });
  const query = useInstanceAuditEvents(filters);

  const orgId = params.get("org_id");
  const organizationOptions = (organizations ?? []).map((org) => ({
    value: org.id,
    label: org.name,
  }));
  // A quick view is on while the URL holds its filters.
  const isActive = (view: { filters: QuickViewFilters }) =>
    Object.entries(view.filters).every(
      ([name, value]) => params.get(name) === value,
    );
  const toggleQuickView = (view: { filters: QuickViewFilters }) => {
    const turnedOff = Object.fromEntries(
      QUICK_VIEWS.filter(isActive)
        .flatMap((active) => Object.keys(active.filters))
        .map((name) => [name, null]),
    );
    setFilters({ ...turnedOff, ...(isActive(view) ? {} : view.filters) });
  };

  return (
    <>
      <AuditEventFilterBar
        actorEmails={(users?.items ?? []).flatMap((user) =>
          user.email ? [user.email] : [],
        )}
        onActorSearchChange={setActorSearch}
      />
      <div className="flex flex-wrap items-center gap-2">
        <div className="w-64">
          <Dropdown
            // The dropdown keeps its own selection: start it again when the
            // URL changes, or when the name of the organization in it arrives.
            key={orgId && `${orgId}:${organizationOptions.length}`}
            testId="super-admin-audit-log-organization"
            clearable
            // An instance-wide event has no organization, so there is none to pick.
            disabled={filters.instance_only === true}
            loading={isLoadingOrganizations}
            placeholder={t(I18nKey.SUPER_ADMIN$ALL_ORGS)}
            options={organizationOptions}
            defaultValue={organizationOptions.find(
              (option) => option.value === orgId,
            )}
            onChange={(option) => setFilters({ org_id: option?.value ?? null })}
          />
        </div>
        <span className="pl-2 text-xs text-muted">
          {t(I18nKey.AUDIT_LOG$QUICK_VIEWS)}
        </span>
        {QUICK_VIEWS.map((view) => (
          <button
            key={view.id}
            type="button"
            data-testid={`super-admin-audit-log-view-${view.id}`}
            aria-pressed={isActive(view)}
            onClick={() => toggleQuickView(view)}
            className={cn(
              formControlFilterTriggerClassName,
              isActive(view) ? "bg-tertiary" : "text-muted hover:text-white",
            )}
          >
            {t(view.label)}
          </button>
        ))}
      </div>
      <AuditEventList
        query={query}
        showOrganization
        onClearFilters={hasFilters ? clearFilters : undefined}
      />
    </>
  );
}

/** Super Admin page: every audited change on the instance, newest first. */
export function SuperAdminAuditLog() {
  const { t } = useTranslation();
  const { data: config } = useConfig();

  // The page follows the same switch as the organization Audit Log.
  if (config?.feature_flags?.enable_audit_log !== true) {
    return <Navigate to={SUPER_ADMIN_PATHS.root} replace />;
  }

  return (
    <div className="flex flex-col gap-4" data-testid="super-admin-audit-log">
      <SuperAdminPageHeader
        title={t(I18nKey.SETTINGS$NAV_AUDIT_LOG)}
        subtitle={t(I18nKey.SUPER_ADMIN$AUDIT_LOG_SUBLINE)}
        action={<AuditEventExportMenu orgId={null} />}
      />
      <SuperAdminAuditLogEvents />
    </div>
  );
}
