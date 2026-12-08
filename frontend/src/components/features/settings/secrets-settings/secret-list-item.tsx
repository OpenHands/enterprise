import { useTranslation } from "react-i18next";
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
  onEdit: () => void;
  onDelete: () => void;
}

export function SecretListItem({
  title,
  description,
  isProxyDelivery = false,
  canEdit = true,
  onEdit,
  onDelete,
}: SecretListItemProps) {
  const { t } = useTranslation();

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

      <td className={settingsListTableCellClassName}>
        <div className="flex items-center justify-end gap-0.5">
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
