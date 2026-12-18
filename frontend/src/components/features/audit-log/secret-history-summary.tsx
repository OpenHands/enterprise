import { useTranslation } from "react-i18next";
import type { AuditEvent } from "#/api/organization-service/audit-events.api";
import { formatDateTime } from "#/components/features/admin-dashboard/usage-dashboard-utils";
import { useSecretHistoryEvent } from "#/hooks/query/use-audit-events";
import { I18nKey } from "#/i18n/declaration";
import { settingsListContainerClassName } from "#/utils/settings-list-classes";
import { cn } from "#/utils/utils";

const whoAndWhen = (event: AuditEvent) => ({
  actor: event.actor_email ?? "-",
  time: formatDateTime(event.occurred_at),
});

/**
 * Above the history of one organization secret: who created the secret and
 * who last replaced its value.
 */
export function SecretHistorySummary({ name }: { name: string }) {
  const { t } = useTranslation();
  const { data: created } = useSecretHistoryEvent(name, "org.secret.created");
  const { data: replaced } = useSecretHistoryEvent(
    name,
    "org.secret.value_replaced",
  );

  // Both answers show together, so the line does not change while it is read.
  if (created === undefined || replaced === undefined) return null;

  return (
    <p
      data-testid="audit-log-secret-summary"
      className={cn(
        settingsListContainerClassName,
        "px-4 py-3 text-sm text-content-2",
      )}
    >
      {created
        ? t(I18nKey.AUDIT_LOG$SECRET_CREATED_BY, {
            name,
            ...whoAndWhen(created),
          })
        : t(I18nKey.AUDIT_LOG$SECRET_CREATOR_UNKNOWN, { name })}{" "}
      {replaced
        ? t(I18nKey.AUDIT_LOG$SECRET_VALUE_REPLACED_BY, whoAndWhen(replaced))
        : t(I18nKey.AUDIT_LOG$SECRET_VALUE_NOT_REPLACED)}
    </p>
  );
}
