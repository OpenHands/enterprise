import { type FormEvent, useState } from "react";
import { useTranslation } from "react-i18next";
import type { OrgSandboxSpecLimits } from "#/api/sandbox-specs-service/org-sandbox-specs-service.api";
import type { SandboxSpec } from "#/api/sandbox-specs-service/sandbox-specs.types";
import { BrandButton } from "#/components/features/settings/brand-button";
import { SettingsInput } from "#/components/features/settings/settings-input";
import { SettingsTextarea } from "#/components/features/settings/settings-textarea";
import {
  EMPTY_SANDBOX_SPEC_FORM,
  type SandboxSpecFormErrors,
  type SandboxSpecFormState,
  buildSandboxSpecPayload,
  toFormState,
  validateSandboxSpecForm,
} from "#/components/features/super-admin/sandbox-spec-form";
import {
  useCreateOrgSandboxSpec,
  useUpdateOrgSandboxSpec,
} from "#/hooks/mutation/use-org-sandbox-spec-mutations";
import { I18nKey } from "#/i18n/declaration";

interface OrgSandboxSpecFormProps {
  /** The spec to edit, or `null` to create one. */
  spec: SandboxSpec | null;
  limits: OrgSandboxSpecLimits;
  onClose: () => void;
}

/**
 * Creates or edits one of the organization's own sandbox specs. It offers the
 * fields an Org Admin may set and shows the maximum a Super Admin allows next
 * to each limited one. The server enforces the limits: a spec over one is
 * refused with a message naming it.
 */
export function OrgSandboxSpecForm({
  spec,
  limits,
  onClose,
}: OrgSandboxSpecFormProps) {
  const { t } = useTranslation();
  const createSpec = useCreateOrgSandboxSpec();
  const updateSpec = useUpdateOrgSandboxSpec();
  const isNew = spec === null;
  const initialForm = spec ? toFormState(spec) : EMPTY_SANDBOX_SPEC_FORM;
  const [form, setForm] = useState<SandboxSpecFormState>(initialForm);

  const errors = validateSandboxSpecForm(form, { isNew });
  const isDirty = JSON.stringify(form) !== JSON.stringify(initialForm);
  const isPending = createSpec.isPending || updateSpec.isPending;
  const canSubmit = Object.keys(errors).length === 0 && isDirty;

  const setField =
    <K extends keyof SandboxSpecFormState>(key: K) =>
    (value: SandboxSpecFormState[K]) =>
      setForm((prev) => ({ ...prev, [key]: value }));

  const integerError = (key: keyof SandboxSpecFormErrors) =>
    errors[key] === "integer"
      ? t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_INTEGER_INVALID)
      : undefined;

  const maxHint = (max: number | string | null) =>
    max === null ? undefined : t(I18nKey.ORG_SANDBOX_SPECS$MAX_HINT, { max });

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (!canSubmit) {
      return;
    }
    const params = {
      name: spec?.name ?? form.name.trim(),
      ...buildSandboxSpecPayload(form),
    };
    (isNew ? createSpec : updateSpec).mutate(params, { onSuccess: onClose });
  };

  return (
    <form
      onSubmit={handleSubmit}
      data-testid="org-sandbox-spec-form"
      className="flex max-w-2xl flex-col gap-6"
    >
      <div className="flex flex-col gap-4">
        <SettingsInput
          testId="org-sandbox-spec-name"
          label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_NAME)}
          type="text"
          value={form.name}
          isDisabled={!isNew}
          onChange={setField("name")}
          error={
            errors.name === "invalid"
              ? t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_NAME_INVALID)
              : undefined
          }
          showRequiredTag={isNew}
          autoComplete="off"
        />
        <SettingsInput
          testId="org-sandbox-spec-image"
          label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_IMAGE)}
          type="text"
          value={form.image}
          onChange={setField("image")}
          showRequiredTag
          autoComplete="off"
        />
        <SettingsInput
          testId="org-sandbox-spec-working-dir"
          label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_WORKING_DIR)}
          type="text"
          value={form.workingDir}
          onChange={setField("workingDir")}
          showRequiredTag
          autoComplete="off"
        />
        <SettingsTextarea
          testId="org-sandbox-spec-command"
          label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_COMMAND)}
          value={form.command}
          description={
            <p className="text-xs text-tertiary-alt">
              {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_COMMAND_HINT)}
            </p>
          }
          onChange={setField("command")}
          rows={2}
          showOptionalTag
        />
        <SettingsTextarea
          testId="org-sandbox-spec-args"
          label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_ARGS)}
          value={form.args}
          description={
            <p className="text-xs text-tertiary-alt">
              {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_ARGS_HINT)}
            </p>
          }
          onChange={setField("args")}
          rows={2}
          showOptionalTag
        />
        <SettingsTextarea
          testId="org-sandbox-spec-environment"
          label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_ENVIRONMENT)}
          value={form.environment}
          description={
            <p className="text-xs text-tertiary-alt">
              {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_ENVIRONMENT_HINT)}
            </p>
          }
          onChange={setField("environment")}
          error={
            errors.environment
              ? t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_ENVIRONMENT_INVALID, {
                  line: errors.environmentLine,
                })
              : undefined
          }
          rows={5}
          showOptionalTag
        />
      </div>

      <div className="flex flex-col gap-4">
        <h3 className="text-sm font-semibold text-white">
          {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_RESOURCES)}
        </h3>
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <SettingsInput
            testId="org-sandbox-spec-cpu-request"
            label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_CPU_REQUEST)}
            hint={maxHint(limits.max_cpu)}
            type="text"
            placeholder="500m"
            value={form.cpuRequest}
            onChange={setField("cpuRequest")}
            showOptionalTag
            autoComplete="off"
          />
          <SettingsInput
            testId="org-sandbox-spec-cpu-limit"
            label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_CPU_LIMIT)}
            hint={maxHint(limits.max_cpu)}
            type="text"
            placeholder="2"
            value={form.cpuLimit}
            onChange={setField("cpuLimit")}
            showOptionalTag
            autoComplete="off"
          />
          <SettingsInput
            testId="org-sandbox-spec-memory-request"
            label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_MEMORY_REQUEST)}
            hint={maxHint(limits.max_memory)}
            type="text"
            placeholder="2Gi"
            value={form.memoryRequest}
            onChange={setField("memoryRequest")}
            showOptionalTag
            autoComplete="off"
          />
          <SettingsInput
            testId="org-sandbox-spec-memory-limit"
            label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_MEMORY_LIMIT)}
            hint={maxHint(limits.max_memory)}
            type="text"
            placeholder="4Gi"
            value={form.memoryLimit}
            onChange={setField("memoryLimit")}
            showOptionalTag
            autoComplete="off"
          />
        </div>
        <p className="text-xs text-tertiary-alt">
          {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_RESOURCES_HINT)}
        </p>
      </div>

      <div className="flex flex-col gap-4">
        <SettingsInput
          testId="org-sandbox-spec-idle-seconds"
          label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_IDLE_SECONDS)}
          hint={maxHint(limits.max_idle_seconds)}
          type="text"
          value={form.idleSeconds}
          description={
            <p className="text-xs text-tertiary-alt">
              {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_IDLE_SECONDS_HINT)}
            </p>
          }
          onChange={setField("idleSeconds")}
          error={integerError("idleSeconds")}
          showOptionalTag
          autoComplete="off"
        />
        <SettingsInput
          testId="org-sandbox-spec-count"
          label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_COUNT)}
          hint={maxHint(limits.max_warm_instances)}
          type="text"
          placeholder="0"
          value={form.count}
          description={
            <p className="text-xs text-tertiary-alt">
              {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_COUNT_HINT)}
            </p>
          }
          onChange={setField("count")}
          error={
            integerError("count") ??
            // A Super Admin put this spec in an egress group, which keeps
            // no warm instances.
            (errors.egressGroup === "warm"
              ? t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_EGRESS_GROUP_WARM_INVALID)
              : undefined)
          }
          showOptionalTag
          autoComplete="off"
        />
      </div>

      <p className="text-xs text-tertiary-alt">
        {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_PROPAGATION_HINT)}
      </p>
      <div className="flex gap-2">
        <BrandButton
          testId="org-sandbox-spec-form-submit"
          type="submit"
          variant="primary"
          isDisabled={!canSubmit || isPending}
        >
          {isNew
            ? t(I18nKey.SUPER_ADMIN$CREATE_SANDBOX_SPEC)
            : t(I18nKey.SETTINGS$SAVE_CHANGES)}
        </BrandButton>
        <BrandButton
          testId="org-sandbox-spec-form-cancel"
          type="button"
          variant="secondary"
          onClick={onClose}
        >
          {t(I18nKey.BUTTON$CANCEL)}
        </BrandButton>
      </div>
    </form>
  );
}
