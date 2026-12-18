import React from "react";
import { useTranslation } from "react-i18next";
import { Check, Copy, X } from "lucide-react";
import { AuditEvent } from "#/api/organization-service/audit-events.api";
import { BrandButton } from "#/components/features/settings/brand-button";
import { ModalBackdrop } from "#/components/shared/modals/modal-backdrop";
import { I18nKey } from "#/i18n/declaration";
import { Pre } from "#/ui/pre";
import { parseDateAsUTC } from "#/utils/format-time-delta";

/** Labels of the sign-in methods this drawer knows; any other shows its raw name. */
const AUTH_METHOD_LABELS: Record<string, I18nKey> = {
  session: I18nKey.AUDIT_LOG$AUTH_SESSION,
  api_key: I18nKey.AUDIT_LOG$AUTH_API_KEY,
};

function DetailRow({
  label,
  children,
}: {
  label: string;
  children: React.ReactNode;
}) {
  return (
    <div className="flex gap-4 border-t border-[var(--oh-border)] py-3 text-sm first:border-t-0">
      <dt className="w-28 shrink-0 text-muted">{label}</dt>
      <dd className="min-w-0 flex-1 break-words text-content-2">{children}</dd>
    </div>
  );
}

interface AuditEventDrawerProps {
  event: AuditEvent;
  /** The action as the table shows it. */
  title: string;
  onClose: () => void;
}

/** The whole of one audit event, with nothing cut off. */
export function AuditEventDrawer({
  event,
  title,
  onClose,
}: AuditEventDrawerProps) {
  const { t } = useTranslation();
  const [copied, setCopied] = React.useState(false);

  const occurredAt = parseDateAsUTC(event.occurred_at);
  const formatTime = (timeZone?: string) =>
    occurredAt.toLocaleString("en-US", {
      dateStyle: "medium",
      timeStyle: "long",
      timeZone,
    });
  const utcTime = formatTime("UTC");
  const localTime = formatTime();

  const authMethodLabel = event.auth_method
    ? AUTH_METHOD_LABELS[event.auth_method]
    : undefined;
  const authMethod = authMethodLabel
    ? t(authMethodLabel)
    : (event.auth_method ?? "-");
  const apiKeyName = event.metadata.api_key_name;

  const json = JSON.stringify(event, null, 2);

  const handleCopy = async () => {
    await navigator.clipboard.writeText(json);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  return (
    <ModalBackdrop onClose={onClose} aria-label={title}>
      <aside
        data-testid="audit-event-drawer"
        className="fixed inset-y-0 right-0 flex w-full max-w-[480px] flex-col gap-4 overflow-y-auto border-l border-[var(--oh-border)] bg-base-secondary p-6"
      >
        <div className="flex items-start justify-between gap-3">
          <h3 className="min-w-0 break-words text-xl font-bold">{title}</h3>
          <button
            type="button"
            data-testid="audit-event-drawer-close"
            aria-label={t(I18nKey.BUTTON$CLOSE)}
            onClick={onClose}
            className="flex shrink-0 cursor-pointer items-center justify-center rounded-sm border-0 bg-transparent p-1 text-tertiary-alt transition-colors hover:bg-surface-raised hover:text-white"
          >
            <X className="size-4" aria-hidden />
          </button>
        </div>

        <dl>
          <DetailRow label={t(I18nKey.AUDIT_LOG$COLUMN_TIME)}>
            <div>{utcTime}</div>
            {localTime !== utcTime && (
              <div className="text-xs text-muted">{localTime}</div>
            )}
          </DetailRow>
          <DetailRow label={t(I18nKey.AUDIT_LOG$COLUMN_ACTOR)}>
            <div>{event.actor_email ?? "-"}</div>
            {event.actor_role && (
              <div className="text-xs text-muted capitalize">
                {event.actor_role === "superadmin"
                  ? t(I18nKey.ORG$ROLE_SUPERADMIN)
                  : event.actor_role}
              </div>
            )}
            {event.actor_user_id && (
              <div className="text-xs text-muted">{event.actor_user_id}</div>
            )}
          </DetailRow>
          <DetailRow label={t(I18nKey.AUDIT_LOG$COLUMN_TARGET)}>
            <div>{event.target_name ?? "-"}</div>
            {event.target_type && (
              <div className="text-xs text-muted">{event.target_type}</div>
            )}
            {event.target_id && event.target_id !== event.target_name && (
              <div className="text-xs text-muted">{event.target_id}</div>
            )}
          </DetailRow>
          {event.changes.length > 0 && (
            <DetailRow label={t(I18nKey.COMMON$CHANGES)}>
              {event.changes.map((change) => (
                // The server returns old and new only for fields that may be shown.
                <div key={change.field}>
                  {"new" in change
                    ? `${change.field}: ${String(change.old ?? "")} → ${String(change.new ?? "")}`
                    : t(I18nKey.AUDIT_LOG$FIELD_CHANGED, {
                        field: change.field,
                      })}
                </div>
              ))}
            </DetailRow>
          )}
          <DetailRow label={t(I18nKey.AUDIT_LOG$COLUMN_IP_ADDRESS)}>
            {event.ip ?? "-"}
          </DetailRow>
          <DetailRow label={t(I18nKey.COMMON$BROWSER)}>
            {event.user_agent ?? "-"}
          </DetailRow>
          <DetailRow label={t(I18nKey.AUDIT_LOG$SIGNED_IN_WITH)}>
            <div>{authMethod}</div>
            {typeof apiKeyName === "string" && (
              <div className="text-xs text-muted">{apiKeyName}</div>
            )}
          </DetailRow>
          <DetailRow label={t(I18nKey.AUDIT_LOG$OUTCOME)}>
            <span className="capitalize">{event.outcome}</span>
          </DetailRow>
          <DetailRow label={t(I18nKey.AUDIT_LOG$COLUMN_ACTION)}>
            <span className="font-mono text-xs">{event.action}</span>
          </DetailRow>
          <DetailRow label={t(I18nKey.AUDIT_LOG$EVENT_ID)}>
            <span className="font-mono text-xs">{event.event_id}</span>
          </DetailRow>
          <DetailRow label={t(I18nKey.AUDIT_LOG$REQUEST_ID)}>
            <span className="font-mono text-xs">{event.request_id ?? "-"}</span>
          </DetailRow>
        </dl>

        <BrandButton
          testId="audit-event-copy-json"
          type="button"
          variant="secondary"
          className="self-start"
          onClick={handleCopy}
          startContent={copied ? <Check size={14} /> : <Copy size={14} />}
        >
          {t(copied ? I18nKey.BUTTON$COPIED : I18nKey.AUDIT_LOG$COPY_JSON)}
        </BrandButton>

        <Pre
          testId="audit-event-json"
          size="small"
          font="mono"
          padding="medium"
          borderRadius="medium"
          className="break-all border border-[var(--oh-border)] bg-base text-content-2"
        >
          {json}
        </Pre>
      </aside>
    </ModalBackdrop>
  );
}
