import { useState, type FormEvent } from "react";
import { useTranslation } from "react-i18next";
import type { OperationalSettings } from "#/api/super-admin-service/super-admin-service.api";
import { BrandButton } from "#/components/features/settings/brand-button";
import { SettingsInput } from "#/components/features/settings/settings-input";
import {
  useOperationalSettings,
  useUpdateOperationalSettings,
} from "#/hooks/query/use-operational-settings";
import { I18nKey } from "#/i18n/declaration";
import { formControlSettingsFieldClassName } from "#/utils/form-control-classes";
import { retrieveAxiosErrorMessage } from "#/utils/retrieve-axios-error-message";

type NumericField = Exclude<keyof OperationalSettings, "allow_public_skills">;
type Category = "automations" | "sandboxes" | "skills";

const fields = {
  automations: [
    {
      key: "max_run_duration",
      label: I18nKey.SUPER_ADMIN$POLICY_MAX_RUN,
      min: 1,
    },
    {
      key: "default_run_duration",
      label: I18nKey.SUPER_ADMIN$POLICY_DEFAULT_RUN,
      min: 1,
    },
    {
      key: "failure_disable_threshold",
      label: I18nKey.SUPER_ADMIN$POLICY_PERMANENT_FAILURES,
      min: 0,
    },
    {
      key: "consecutive_failure_disable_threshold",
      label: I18nKey.SUPER_ADMIN$POLICY_CONSECUTIVE_FAILURES,
      min: 0,
    },
    {
      key: "consecutive_failure_disable_window_hours",
      label: I18nKey.SUPER_ADMIN$POLICY_FAILURE_WINDOW,
      min: 0.01,
      step: 0.01,
    },
    {
      key: "sandbox_cleanup_delay_seconds",
      label: I18nKey.SUPER_ADMIN$POLICY_POST_RUN_RETENTION,
      min: 0,
    },
  ],
  sandboxes: [
    {
      key: "concurrent_sandboxes",
      label: I18nKey.SUPER_ADMIN$POLICY_CONCURRENT,
      min: 1,
    },
    {
      key: "daily_sandbox_quota",
      label: I18nKey.SUPER_ADMIN$POLICY_DAILY,
      min: 0,
    },
  ],
  skills: [],
} satisfies Record<
  Category,
  { key: NumericField; label: I18nKey; min: number; step?: number }[]
>;

const categoryHints = {
  sandboxes: I18nKey.SUPER_ADMIN$POLICY_SANDBOXES_HINT,
  skills: I18nKey.SUPER_ADMIN$POLICY_SKILLS_HINT,
};

export function OperationalSettingsForm({ category }: { category: Category }) {
  const { t } = useTranslation();
  const query = useOperationalSettings();
  const save = useUpdateOperationalSettings();
  const [draft, setDraft] = useState<
    Partial<Record<keyof OperationalSettings, string>>
  >({});
  const settings = query.data;

  if (query.isPending)
    return <p role="status">{t(I18nKey.SUPER_ADMIN$POLICY_LOADING)}</p>;
  if (!settings)
    return <p role="alert">{t(I18nKey.SUPER_ADMIN$POLICY_LOAD_ERROR)}</p>;

  const fieldValue = (key: keyof OperationalSettings) =>
    draft[key] ?? String(settings[key] ?? "");

  const setField = (key: keyof OperationalSettings, value: string) => {
    save.reset();
    setDraft((previous) => ({ ...previous, [key]: value }));
  };

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const changes: Partial<OperationalSettings> = {};
    for (const { key } of fields[category]) {
      const value = draft[key];
      if (value !== undefined && value !== String(settings[key] ?? "")) {
        changes[key] = value === "" ? null : Number(value);
      }
    }
    if (category === "skills" && draft.allow_public_skills !== undefined) {
      const value = draft.allow_public_skills;
      if (value !== String(settings.allow_public_skills ?? "")) {
        changes.allow_public_skills = value === "" ? null : value === "true";
      }
    }
    if (Object.keys(changes).length) {
      save.mutate(changes, { onSuccess: () => setDraft({}) });
    }
  };

  const dirty = Object.entries(draft).some(
    ([key, value]) =>
      value !== String(settings[key as keyof OperationalSettings] ?? ""),
  );

  const numericGroups =
    category === "automations"
      ? [
          {
            label: I18nKey.SUPER_ADMIN$POLICY_RUN_TIME_GROUP,
            groupFields: fields.automations.slice(0, 2),
          },
          {
            label: I18nKey.SUPER_ADMIN$POLICY_FAILURE_GROUP,
            groupFields: fields.automations.slice(2, 5),
          },
          {
            label: I18nKey.SUPER_ADMIN$POLICY_RETENTION_GROUP,
            groupFields: fields.automations.slice(5),
          },
        ]
      : [
          {
            label: I18nKey.SUPER_ADMIN$POLICY_QUOTA_GROUP,
            groupFields: fields.sandboxes,
          },
        ];

  return (
    <form
      className="flex max-w-2xl flex-col gap-4"
      onSubmit={submit}
      aria-label={t(
        {
          automations: I18nKey.SUPER_ADMIN$POLICY_AUTOMATIONS,
          sandboxes: I18nKey.SUPER_ADMIN$POLICY_SANDBOXES,
          skills: I18nKey.SUPER_ADMIN$POLICY_SKILLS,
        }[category],
      )}
    >
      {category !== "automations" && (
        <p className="text-xs text-[var(--oh-muted)]">
          {t(categoryHints[category])}
        </p>
      )}
      {category === "skills" ? (
        <label className="flex flex-col gap-2 self-start text-sm">
          {t(I18nKey.SUPER_ADMIN$POLICY_ALLOW_PUBLIC_SKILLS)}
          <select
            className={formControlSettingsFieldClassName}
            value={fieldValue("allow_public_skills")}
            disabled={save.isPending}
            onChange={(event) =>
              setField("allow_public_skills", event.target.value)
            }
          >
            <option value="">{t(I18nKey.SUPER_ADMIN$POLICY_INHERIT)}</option>
            <option value="true">{t(I18nKey.SUPER_ADMIN$POLICY_ALLOW)}</option>
            <option value="false">
              {t(I18nKey.SUPER_ADMIN$POLICY_DISALLOW)}
            </option>
          </select>
        </label>
      ) : (
        numericGroups.map(({ label, groupFields }) => (
          <fieldset className="flex min-w-0 flex-col gap-3" key={label}>
            <legend className="mb-2 text-sm font-medium">{t(label)}</legend>
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              {groupFields.map(({ key, label, min, ...field }) => (
                <SettingsInput
                  key={key}
                  name={key}
                  type="number"
                  label={t(label)}
                  value={fieldValue(key)}
                  placeholder={t(I18nKey.SUPER_ADMIN$POLICY_INHERIT)}
                  min={min}
                  max={
                    key === "consecutive_failure_disable_window_hours"
                      ? 87600
                      : 2147483647
                  }
                  step={"step" in field ? field.step : 1}
                  isDisabled={save.isPending}
                  onChange={(value) => setField(key, value)}
                />
              ))}
            </div>
          </fieldset>
        ))
      )}
      {save.isError && (
        <p role="alert" className="text-sm text-red-400">
          {retrieveAxiosErrorMessage(save.error) || t(I18nKey.ERROR$GENERIC)}
        </p>
      )}
      <BrandButton
        type="submit"
        variant="primary"
        className="self-start"
        isDisabled={!dirty || save.isPending}
      >
        {t(I18nKey.SETTINGS$SAVE_CHANGES)}
      </BrandButton>
      {save.isSuccess && (
        <p role="status" className="text-sm">
          {t(I18nKey.SUPER_ADMIN$POLICY_SAVED)}
        </p>
      )}
    </form>
  );
}
