import { useState } from "react";
import { Navigate } from "react-router";
import { useTranslation } from "react-i18next";
import type { AuditEventFilters } from "#/api/organization-service/audit-events.api";
import { AuditEventList } from "#/components/features/audit-log/audit-event-list";
import { SUPER_ADMIN_PATHS } from "#/constants/super-admin-nav";
import { useInstanceAuditEvents } from "#/hooks/query/use-audit-events";
import { useConfig } from "#/hooks/query/use-config";
import { useSuperAdminTeamOrganizations } from "#/hooks/query/use-super-admin";
import { I18nKey } from "#/i18n/declaration";
import { Dropdown } from "#/ui/dropdown/dropdown";
import { formControlFilterTriggerClassName } from "#/utils/form-control-classes";
import { cn } from "#/utils/utils";
import { SuperAdminPageHeader } from "./super-admin-chrome";

/** Preset filters for common checks. One is active at a time. */
const QUICK_VIEWS: {
  id: string;
  label: I18nKey;
  filters: AuditEventFilters;
}[] = [
  {
    id: "instance",
    label: I18nKey.AUDIT_LOG$QUICK_VIEW_INSTANCE,
    filters: { instance_only: true },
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
  const [orgId, setOrgId] = useState<string | null>(null);
  const [quickView, setQuickView] = useState<string | null>(null);
  const { data: organizations, isLoading: isLoadingOrganizations } =
    useSuperAdminTeamOrganizations();

  const quickViewFilters = QUICK_VIEWS.find(
    (view) => view.id === quickView,
  )?.filters;
  // An instance-wide event has no organization, so there is none to pick.
  const instanceOnly = quickViewFilters?.instance_only === true;
  const query = useInstanceAuditEvents({
    ...(orgId && !instanceOnly ? { org_id: orgId } : {}),
    ...quickViewFilters,
  });

  return (
    <>
      <div className="flex flex-wrap items-center gap-2">
        <div className="w-64">
          <Dropdown
            testId="super-admin-audit-log-organization"
            clearable
            disabled={instanceOnly}
            loading={isLoadingOrganizations}
            placeholder={t(I18nKey.SUPER_ADMIN$ALL_ORGS)}
            options={(organizations ?? []).map((org) => ({
              value: org.id,
              label: org.name,
            }))}
            onChange={(option) => setOrgId(option?.value ?? null)}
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
            aria-pressed={view.id === quickView}
            onClick={() => setQuickView(view.id === quickView ? null : view.id)}
            className={cn(
              formControlFilterTriggerClassName,
              view.id === quickView
                ? "bg-tertiary"
                : "text-muted hover:text-white",
            )}
          >
            {t(view.label)}
          </button>
        ))}
      </div>
      <AuditEventList query={query} showOrganization />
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
      />
      <SuperAdminAuditLogEvents />
    </div>
  );
}
