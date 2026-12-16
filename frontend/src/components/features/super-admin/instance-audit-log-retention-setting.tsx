import { type FormEvent, useState } from "react";
import { useTranslation } from "react-i18next";
import { BrandButton } from "#/components/features/settings/brand-button";
import { SettingsInput } from "#/components/features/settings/settings-input";
import { useUpdateAuditLogRetention } from "#/hooks/mutation/use-update-audit-log-retention";
import { useAuditLogRetention } from "#/hooks/query/use-audit-events";
import { I18nKey } from "#/i18n/declaration";

// The range the API accepts.
const MIN_DAYS = 1;
const MAX_DAYS = 3650;

const isValidDays = (value: string) =>
  /^\d+$/.test(value) && Number(value) >= MIN_DAYS && Number(value) <= MAX_DAYS;

function RetentionField({ retentionDays }: { retentionDays: number }) {
  const { t } = useTranslation();
  const { mutate: saveRetention, isPending } = useUpdateAuditLogRetention();
  const [draft, setDraft] = useState(String(retentionDays));

  const days = draft.trim();
  const isValid = isValidDays(days);
  const canSubmit = isValid && Number(days) !== retentionDays;

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (canSubmit) {
      saveRetention(Number(days));
    }
  };

  // Only the input is capped, so the label and hint stay on one line.
  return (
    <form
      onSubmit={handleSubmit}
      data-testid="instance-audit-log-retention"
      className="flex flex-col gap-4"
    >
      <SettingsInput
        testId="instance-audit-log-retention-days"
        name="auditLogRetentionDays"
        type="text"
        inputClassName="max-w-md"
        labelClassName="shrink-0"
        label={t(I18nKey.SUPER_ADMIN$INSTANCE_AUDIT_LOG_RETENTION)}
        hint={t(I18nKey.SUPER_ADMIN$INSTANCE_AUDIT_LOG_RETENTION_HINT)}
        value={draft}
        onChange={setDraft}
        error={
          isValid
            ? undefined
            : t(I18nKey.SUPER_ADMIN$INSTANCE_AUDIT_LOG_RETENTION_INVALID)
        }
        autoComplete="off"
      />
      <BrandButton
        testId="instance-audit-log-retention-submit"
        type="submit"
        variant="primary"
        className="self-start"
        isDisabled={!canSubmit || isPending}
      >
        {t(I18nKey.SETTINGS$SAVE_CHANGES)}
      </BrandButton>
    </form>
  );
}

/**
 * How many days audit events are kept. Older events are deleted by the
 * retention job, whether or not the Audit Log page is turned on.
 */
export function InstanceAuditLogRetentionSetting() {
  const { data: retention } = useAuditLogRetention();

  // Remounted on save, so the field follows the saved value.
  return retention ? (
    <RetentionField
      key={retention.retention_days}
      retentionDays={retention.retention_days}
    />
  ) : null;
}
