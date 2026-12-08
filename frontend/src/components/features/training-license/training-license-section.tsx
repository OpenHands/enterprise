import { useTranslation } from "react-i18next";
import { SettingsSwitch } from "#/components/features/settings/settings-switch";
import { useUpdateTrainingLicense } from "#/hooks/mutation/use-update-training-license";
import { useTrainingLicense } from "#/hooks/query/use-training-license";
import { TERMS_OF_SERVICE_URL } from "#/constants/legal-links";
import { I18nKey } from "#/i18n/declaration";
import {
  formControlBorderClassName,
  formControlRadiusClassName,
  formControlSurfaceClassName,
} from "#/utils/form-control-classes";
import { cn } from "#/utils/utils";

export function TrainingLicenseSection({ className }: { className?: string }) {
  const { t } = useTranslation();
  const { data: status } = useTrainingLicense();
  const { mutate: updateTrainingLicense, isPending } =
    useUpdateTrainingLicense();

  if (!status?.enabled) {
    return null;
  }

  return (
    <div
      data-testid="training-license-section"
      className={cn(
        formControlBorderClassName,
        formControlRadiusClassName,
        formControlSurfaceClassName,
        "flex flex-col gap-2 px-4 py-4",
        className,
      )}
    >
      <SettingsSwitch
        testId="training-license-toggle"
        isToggled={status.opted_in}
        isDisabled={isPending}
        onToggle={(optedIn) => updateTrainingLicense(optedIn)}
        togglePosition="right"
      >
        {t(I18nKey.TRAINING_LICENSE$SETTINGS_TITLE, {
          amount: status.credit_amount,
        })}
      </SettingsSwitch>
      <p className="text-xs text-muted">
        {t(I18nKey.TRAINING_LICENSE$SETTINGS_DESCRIPTION, {
          amount: status.credit_amount,
        })}{" "}
        <a
          href={TERMS_OF_SERVICE_URL}
          target="_blank"
          rel="noopener noreferrer"
          className="underline"
        >
          {t(I18nKey.CTA$LEARN_MORE)}
        </a>
      </p>
    </div>
  );
}
