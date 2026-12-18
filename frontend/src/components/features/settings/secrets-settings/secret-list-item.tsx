import { useTranslation } from "react-i18next";
import { Link } from "react-router";
import { History } from "lucide-react";
import type {
  AuditEvent,
  OrgSecretAuditSummary,
} from "#/api/organization-service/audit-events.api";
import { formatDateTime } from "#/components/features/admin-dashboard/usage-dashboard-utils";
import { ACTION_LABELS } from "#/components/features/audit-log/audit-event-list";
import { I18nKey } from "#/i18n/declaration";
import { cn } from "#/utils/utils";
import {
  settingsListIconActionButtonClassName,
  settingsListRowClassName,
  settingsListTableCellClassName,
  settingsListTableRowClassName,
} from "#/utils/settings-list-classes";
import EditIcon from "#/icons/u-edit.svg?react";
import DeleteIcon from "#/icons/u-delete.svg?react";

export function SecretListItemSkeleton() {
  return (
    <div
      className={cn(
        settingsListRowClassName,
        "justify-between border-t border-[var(--oh-border)] first:border-t-0",
      )}
    >
      <div className="flex min-w-0 flex-1 items-center gap-4">
        <span className="skeleton h-4 w-1/4" />
        <span className="skeleton h-4 w-1/2" />
      </div>
      <div className="flex items-center gap-1">
        <span className="skeleton h-4 w-4" />
        <span className="skeleton h-4 w-4" />
      </div>
    </div>
  );
}

/**
 * Who did something to a secret and when, from the audit log. Once the log
 * has loaded, a secret it has no such event for shows as unknown.
 */
function AuditCell({
  event,
  isLoaded,
  detail,
}: {
  event?: AuditEvent | null;
  isLoaded: boolean;
  detail?: string;
}) {
  const { t } = useTranslation();

  if (!event) {
    return (
      <td className={cn(settingsListTableCellClassName, "text-muted")}>
        {isLoaded ? t(I18nKey.COMMON$UNKNOWN) : ""}
      </td>
    );
  }

  const time = formatDateTime(event.occurred_at);

  return (
    <td className={settingsListTableCellClassName}>
      <div
        className="truncate text-content-2"
        title={event.actor_email ?? undefined}
      >
        {event.actor_email ?? "-"}
      </div>
      <div className="truncate text-xs text-muted" title={time}>
        {time}
      </div>
      {detail && (
        <div className="truncate text-xs text-muted" title={detail}>
          {detail}
        </div>
      )}
    </td>
  );
}

interface SecretListItemProps {
  title: string;
  description?: string;
  /** Shows the "Proxy" badge: the secret is delivered through the secret
   * proxy, so its value never enters a sandbox. */
  isProxyDelivery?: boolean;
  /** When false, the edit and delete action buttons are hidden. The
   * parent component derives this from the secret's scope and the
   * current user's permissions. */
  canEdit?: boolean;
  /** Adds the "Created by" and "Last changed" cells and the "View history"
   * link, for a user who may view the audit log. */
  showAudit?: boolean;
  /** What the audit log says about the secret: `null` when it says nothing,
   * `undefined` while it loads. */
  auditSummary?: OrgSecretAuditSummary | null;
  onEdit: () => void;
  onDelete: () => void;
}

export function SecretListItem({
  title,
  description,
  isProxyDelivery = false,
  canEdit = true,
  showAudit = false,
  auditSummary,
  onEdit,
  onDelete,
}: SecretListItemProps) {
  const { t } = useTranslation();
  // `null` says the log has loaded and has nothing on this secret.
  const isAuditLoaded = auditSummary !== undefined;
  const lastChanged = auditSummary?.last_changed;
  const lastAction = lastChanged && ACTION_LABELS[lastChanged.action];

  return (
    <tr data-testid="secret-item" className={settingsListTableRowClassName}>
      <td
        className={cn(
          settingsListTableCellClassName,
          "text-content-2 truncate",
        )}
        title={title}
      >
        {title}
        {isProxyDelivery ? (
          <span
            data-testid="secret-proxy-badge"
            className="ml-2 inline-flex items-center rounded-full bg-blue-500/15 px-2 py-0.5 text-xs font-medium text-blue-300"
          >
            {t(I18nKey.SECRETS$PROXY_BADGE)}
          </span>
        ) : null}
      </td>

      <td
        className={cn(
          settingsListTableCellClassName,
          "truncate text-content-2 opacity-80",
        )}
        title={description || ""}
      >
        {description || ""}
      </td>

      {showAudit && (
        <>
          <AuditCell isLoaded={isAuditLoaded} event={auditSummary?.created} />
          <AuditCell
            isLoaded={isAuditLoaded}
            event={lastChanged}
            detail={lastAction && t(lastAction)}
          />
        </>
      )}

      <td className={settingsListTableCellClassName}>
        <div className="flex items-center justify-end gap-0.5">
          {showAudit && (
            <Link
              data-testid="view-secret-history-link"
              to={`/settings/audit-log?secret_history=${title}`}
              aria-label={`${t(I18nKey.AUDIT_LOG$VIEW_HISTORY)}: ${title}`}
              title={t(I18nKey.AUDIT_LOG$VIEW_HISTORY)}
              className={settingsListIconActionButtonClassName}
            >
              <History className="size-4" aria-hidden />
            </Link>
          )}
          {canEdit && (
            <>
              <button
                data-testid="edit-secret-button"
                type="button"
                onClick={onEdit}
                aria-label={`Edit ${title}`}
                className={settingsListIconActionButtonClassName}
              >
                <EditIcon width={16} height={16} />
              </button>
              <button
                data-testid="delete-secret-button"
                type="button"
                onClick={onDelete}
                aria-label={`Delete ${title}`}
                className={settingsListIconActionButtonClassName}
              >
                <DeleteIcon width={16} height={16} />
              </button>
            </>
          )}
        </div>
      </td>
    </tr>
  );
}
