import React from "react";
import { useTranslation } from "react-i18next";
import { ChevronDown } from "lucide-react";
import {
  AuditExportFormat,
  auditEventsService,
} from "#/api/organization-service/audit-events.api";
import { ExportIcon } from "#/components/shared/icons/inline-icons";
import { useAuditEventFilters } from "#/hooks/use-audit-event-filters";
import { useClickOutsideElement } from "#/hooks/use-click-outside-element";
import { I18nKey } from "#/i18n/declaration";
import { dropdownMenuRowForegroundClassName } from "#/utils/dropdown-classes";
import { formControlFilterTriggerClassName } from "#/utils/form-control-classes";

const FORMATS: { format: AuditExportFormat; label: I18nKey }[] = [
  { format: "csv", label: I18nKey.AUDIT_LOG$EXPORT_CSV },
  { format: "ndjson", label: I18nKey.AUDIT_LOG$EXPORT_NDJSON },
];

interface AuditEventExportMenuProps {
  /** The organization whose events are exported. Null for the instance-wide log. */
  orgId: string | null;
}

/** Downloads the events that match the filters of an Audit Log page as one file. */
export function AuditEventExportMenu({ orgId }: AuditEventExportMenuProps) {
  const { t } = useTranslation();
  const { filters } = useAuditEventFilters();
  const [open, setOpen] = React.useState(false);
  const ref = useClickOutsideElement<HTMLDivElement>(() => setOpen(false));

  return (
    <div ref={ref} className="relative shrink-0">
      <button
        type="button"
        data-testid="audit-log-export"
        aria-expanded={open}
        aria-haspopup="true"
        onClick={() => setOpen((current) => !current)}
        className={formControlFilterTriggerClassName}
      >
        <ExportIcon />
        {t(I18nKey.AUDIT_LOG$EXPORT)}
        <ChevronDown className="size-4 shrink-0 text-[var(--oh-muted)]" />
      </button>
      {open && (
        <div
          data-testid="audit-log-export-menu"
          className="absolute right-0 top-full z-50 mt-2 w-72 rounded-xl border border-[var(--oh-border)] bg-[var(--oh-surface-raised)] p-1 shadow-lg"
        >
          {FORMATS.map(({ format, label }) => (
            // A link, so the browser writes the file to disk as it arrives.
            <a
              key={format}
              data-testid={`audit-log-export-${format}`}
              href={auditEventsService.exportUrl(orgId, filters, format)}
              download
              onClick={() => setOpen(false)}
              className={dropdownMenuRowForegroundClassName}
            >
              {t(label)}
            </a>
          ))}
          <p className="mt-1 border-t border-[var(--oh-border)] px-2 py-2 text-xs text-muted">
            {t(I18nKey.AUDIT_LOG$EXPORT_HINT)}
          </p>
        </div>
      )}
    </div>
  );
}
