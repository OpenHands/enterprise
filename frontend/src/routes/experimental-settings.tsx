import { AxiosError } from "axios";
import { useTranslation } from "react-i18next";
import { SettingsSwitch } from "#/components/features/settings/settings-switch";
import { useUpdateExperimentalFeature } from "#/hooks/mutation/use-update-experimental-feature";
import { useExperimentalFeatures } from "#/hooks/query/use-experimental-features";
import { I18nKey } from "#/i18n/declaration";
import { Typography } from "#/ui/typography";
import { displayErrorToast } from "#/utils/custom-toast-handlers";
import {
  formControlSwitchDescriptionClassName,
  formControlSwitchFieldClassName,
} from "#/utils/form-control-classes";
import { retrieveAxiosErrorMessage } from "#/utils/retrieve-axios-error-message";
import { cn } from "#/utils/utils";

/**
 * Personal "Experimental" page (SaaS): switches for Agent Canvas features that
 * are still in trial. Each switch saves as soon as it is toggled and reaches
 * the sandbox of conversations started afterwards.
 */
export default function ExperimentalSettingsScreen() {
  const { t } = useTranslation();
  const { data: features, isLoading } = useExperimentalFeatures();
  const {
    mutate: updateFeature,
    variables,
    isPending,
  } = useUpdateExperimentalFeature();

  if (isLoading) return null;

  return (
    <div data-testid="experimental-settings-screen" className="h-full">
      <div className="flex flex-col gap-6">
        <Typography.Paragraph className="text-xs leading-5 text-[var(--oh-muted)]">
          {t(I18nKey.SETTINGS$EXPERIMENTAL_NEW_CONVERSATIONS_NOTE)}
        </Typography.Paragraph>
        {features?.map((feature) => (
          <div key={feature.key} className={formControlSwitchFieldClassName}>
            <SettingsSwitch
              testId={`experimental-feature-${feature.key}`}
              isToggled={feature.enabled}
              isDisabled={isPending && variables?.key === feature.key}
              onToggle={(enabled) =>
                updateFeature(
                  { key: feature.key, enabled },
                  {
                    onError: (error) => {
                      const message = retrieveAxiosErrorMessage(
                        error as AxiosError,
                      );
                      displayErrorToast(message || t(I18nKey.ERROR$GENERIC));
                    },
                  },
                )
              }
            >
              {feature.label}
            </SettingsSwitch>
            <Typography.Paragraph
              className={cn(
                formControlSwitchDescriptionClassName,
                "text-xs leading-5 text-[var(--oh-muted)]",
              )}
            >
              {feature.description}
            </Typography.Paragraph>
          </div>
        ))}
      </div>
    </div>
  );
}
