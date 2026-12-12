import { useTranslation } from "react-i18next";
import { SettingsSwitch } from "#/components/features/settings/settings-switch";
import { I18nKey } from "#/i18n/declaration";
import { useInstanceSettings } from "#/hooks/query/use-super-admin";
import { useUpdateInstanceSettings } from "#/hooks/mutation/use-super-admin-mutations";

/**
 * LiteLLM proxy verbose-logging toggle.
 *
 * Persists `set_verbose`, `disable_error_logs`, and `log_level` for the proxy.
 * The proxy reads them on next restart; they are not applied dynamically.
 */
export function InstanceLitellmVerboseLogsSetting() {
  const { t } = useTranslation();
  const { data: instanceSettings } = useInstanceSettings();
  const { mutate: updateInstanceSettings } = useUpdateInstanceSettings();

  const isToggled =
    instanceSettings?.litellm_log_settings?.set_verbose === true;

  return (
    <SettingsSwitch
      testId="instance-litellm-verbose-logs"
      isToggled={isToggled}
      onToggle={(enabled) =>
        updateInstanceSettings({
          litellm_log_settings: {
            set_verbose: enabled,
            disable_error_logs: !enabled,
            log_level: enabled ? "INFO" : "ERROR",
          },
        })
      }
      hint={t(I18nKey.SUPER_ADMIN$INSTANCE_LITELLM_VERBOSE_LOGS_HINT)}
    >
      {t(I18nKey.SUPER_ADMIN$INSTANCE_LITELLM_VERBOSE_LOGS)}
    </SettingsSwitch>
  );
}
