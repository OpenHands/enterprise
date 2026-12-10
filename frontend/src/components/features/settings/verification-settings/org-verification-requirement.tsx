import { useTranslation } from "react-i18next";
import { SettingsSwitch } from "#/components/features/settings/settings-switch";
import { I18nKey } from "#/i18n/declaration";
import { Typography } from "#/ui/typography";

/**
 * Conversation-settings keys the org's "Require confirmation" governs. Locked
 * members see them disabled and never send them on save.
 */
export const ORG_REQUIRED_VERIFICATION_FIELD_KEYS: ReadonlySet<string> =
  new Set(["confirmation_mode", "security_analyzer"]);

/** The org-only "Require confirmation" switch on Organization Defaults. */
export function RequireConfirmationSwitch({
  isToggled,
  isDisabled,
  needsConfirmationMode,
  onToggle,
}: {
  isToggled: boolean;
  isDisabled: boolean;
  /** The switch is on but the org's own confirmation mode is off. */
  needsConfirmationMode: boolean;
  onToggle: (value: boolean) => void;
}) {
  const { t } = useTranslation();

  return (
    <div className="flex flex-col gap-1">
      <SettingsSwitch
        testId="org-require-verification-confirmation"
        isToggled={isToggled}
        isDisabled={isDisabled}
        onToggle={onToggle}
      >
        {t(I18nKey.SETTINGS$VERIFICATION_REQUIRE_CONFIRMATION)}
      </SettingsSwitch>
      <Typography.Paragraph className="text-tertiary-alt text-xs leading-5">
        {t(I18nKey.SETTINGS$VERIFICATION_REQUIRE_CONFIRMATION_HINT)}
      </Typography.Paragraph>
      {needsConfirmationMode ? (
        <Typography.Paragraph
          testId="org-require-verification-confirmation-needs-mode"
          className="text-danger text-xs leading-5"
        >
          {t(I18nKey.SETTINGS$VERIFICATION_REQUIRE_CONFIRMATION_NEEDS_MODE)}
        </Typography.Paragraph>
      ) : null}
    </div>
  );
}

/** Shown to members whose verification settings their organization requires. */
export function RequiredByOrganizationNotice() {
  const { t } = useTranslation();

  return (
    <div
      data-testid="verification-required-by-organization"
      className="flex flex-col gap-1 rounded-md border border-tertiary p-3"
    >
      <Typography.Paragraph className="text-sm font-medium">
        {t(I18nKey.SETTINGS$VERIFICATION_REQUIRED_BY_ORGANIZATION)}
      </Typography.Paragraph>
      <Typography.Paragraph className="text-tertiary-alt text-xs leading-5">
        {t(I18nKey.SETTINGS$VERIFICATION_REQUIRED_BY_ORGANIZATION_DESCRIPTION)}
      </Typography.Paragraph>
    </div>
  );
}
