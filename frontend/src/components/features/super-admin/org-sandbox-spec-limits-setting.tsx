import { type FormEvent, useState } from "react";
import { useTranslation } from "react-i18next";
import type { OrgSandboxSpecLimits } from "#/api/sandbox-specs-service/org-sandbox-specs-service.api";
import { BrandButton } from "#/components/features/settings/brand-button";
import { SettingsInput } from "#/components/features/settings/settings-input";
import { useUpdateOrgSandboxSpecLimits } from "#/hooks/mutation/use-org-sandbox-spec-mutations";
import { useOrgSandboxSpecLimits } from "#/hooks/query/use-org-sandbox-specs";
import { I18nKey } from "#/i18n/declaration";

type LimitsForm = Record<keyof OrgSandboxSpecLimits, string>;

const toForm = (limits: OrgSandboxSpecLimits): LimitsForm => ({
  max_specs: String(limits.max_specs ?? ""),
  max_warm_instances: String(limits.max_warm_instances ?? ""),
  max_cpu: limits.max_cpu ?? "",
  max_memory: limits.max_memory ?? "",
  max_idle_seconds: String(limits.max_idle_seconds ?? ""),
});

const isWholeNumber = (value: string, minimum: number) =>
  !value.trim() || (/^\d+$/.test(value.trim()) && Number(value) >= minimum);

const toNumber = (value: string) => (value.trim() ? Number(value) : null);

function LimitsFields({ limits }: { limits: OrgSandboxSpecLimits }) {
  const { t } = useTranslation();
  const { mutate: saveLimits, isPending } = useUpdateOrgSandboxSpecLimits();
  const initialForm = toForm(limits);
  const [form, setForm] = useState(initialForm);

  const setField = (key: keyof LimitsForm) => (value: string) =>
    setForm((prev) => ({ ...prev, [key]: value }));
  const integerError = (key: keyof LimitsForm, minimum: number) =>
    isWholeNumber(form[key], minimum)
      ? undefined
      : t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_INTEGER_INVALID);
  const errors = {
    max_specs: integerError("max_specs", 0),
    max_warm_instances: integerError("max_warm_instances", 0),
    max_idle_seconds: integerError("max_idle_seconds", 1),
  };
  const canSubmit =
    !Object.values(errors).some(Boolean) &&
    JSON.stringify(form) !== JSON.stringify(initialForm);

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (!canSubmit) {
      return;
    }
    saveLimits({
      max_specs: toNumber(form.max_specs),
      max_warm_instances: toNumber(form.max_warm_instances),
      max_cpu: form.max_cpu.trim() || null,
      max_memory: form.max_memory.trim() || null,
      max_idle_seconds: toNumber(form.max_idle_seconds),
    });
  };

  return (
    <form
      onSubmit={handleSubmit}
      data-testid="org-sandbox-spec-limits"
      className="flex max-w-2xl flex-col gap-4"
    >
      <div className="flex flex-col gap-1">
        <h3 className="text-sm font-semibold text-white">
          {t(I18nKey.SUPER_ADMIN$ORG_SANDBOX_SPEC_LIMITS)}
        </h3>
        <p className="text-xs text-[var(--oh-muted)]">
          {t(I18nKey.SUPER_ADMIN$ORG_SANDBOX_SPEC_LIMITS_HINT)}
        </p>
      </div>
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
        <SettingsInput
          testId="org-sandbox-spec-limit-max-specs"
          label={t(I18nKey.SUPER_ADMIN$ORG_SANDBOX_SPEC_MAX_SPECS)}
          type="text"
          value={form.max_specs}
          onChange={setField("max_specs")}
          error={errors.max_specs}
          autoComplete="off"
        />
        <SettingsInput
          testId="org-sandbox-spec-limit-max-warm-instances"
          label={t(I18nKey.SUPER_ADMIN$ORG_SANDBOX_SPEC_MAX_WARM_INSTANCES)}
          type="text"
          value={form.max_warm_instances}
          onChange={setField("max_warm_instances")}
          error={errors.max_warm_instances}
          autoComplete="off"
        />
        <SettingsInput
          testId="org-sandbox-spec-limit-max-cpu"
          label={t(I18nKey.SUPER_ADMIN$ORG_SANDBOX_SPEC_MAX_CPU)}
          type="text"
          placeholder="4"
          value={form.max_cpu}
          onChange={setField("max_cpu")}
          autoComplete="off"
        />
        <SettingsInput
          testId="org-sandbox-spec-limit-max-memory"
          label={t(I18nKey.SUPER_ADMIN$ORG_SANDBOX_SPEC_MAX_MEMORY)}
          type="text"
          placeholder="8Gi"
          value={form.max_memory}
          onChange={setField("max_memory")}
          autoComplete="off"
        />
        <SettingsInput
          testId="org-sandbox-spec-limit-max-idle-seconds"
          label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_IDLE_SECONDS)}
          type="text"
          value={form.max_idle_seconds}
          onChange={setField("max_idle_seconds")}
          error={errors.max_idle_seconds}
          autoComplete="off"
        />
      </div>
      <BrandButton
        testId="org-sandbox-spec-limits-submit"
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
 * The limits Org Admins must stay within on the sandbox specs they manage.
 * An invalid CPU or memory quantity is refused by the API, with its reason.
 */
export function OrgSandboxSpecLimitsSetting() {
  const { data: limits } = useOrgSandboxSpecLimits();

  // Remounted on save, so the form follows the saved limits.
  return limits ? (
    <LimitsFields key={JSON.stringify(limits)} limits={limits} />
  ) : null;
}
