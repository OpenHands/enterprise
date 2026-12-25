import { type FormEvent, useState } from "react";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router";
import type { SandboxSpec } from "#/api/sandbox-specs-service/sandbox-specs.types";
import {
  useCreateSandboxSpec,
  useRebuildSandboxSpec,
  useUpdateSandboxSpec,
} from "#/hooks/mutation/use-sandbox-spec-mutations";
import { useSandboxSpecProvider } from "#/hooks/use-sandbox-spec-provider";
import { I18nKey } from "#/i18n/declaration";
import { TemplateStatus } from "./opensandbox-template-status";
import {
  EMPTY_OPENSANDBOX_SPEC_FORM,
  type SandboxSpecFormState,
  buildSandboxSpecPayload,
  toFormState,
  validateOpenSandboxSpecForm,
} from "./sandbox-spec-form";
import {
  BrandButton,
  SettingsInput,
  SettingsTextarea,
} from "./super-admin-chrome";
import { sandboxSpecPath } from "./super-admin-sandbox-specs";

interface OpenSandboxSpecFormProps {
  spec: SandboxSpec | null;
  /** What a spec without an image starts. */
  defaultImage: string;
}

/** Creates or edits a sandbox spec for OpenSandbox, and shows its template. */
export function OpenSandboxSpecForm({
  spec,
  defaultImage,
}: OpenSandboxSpecFormProps) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { search } = useSandboxSpecProvider();
  const createSpec = useCreateSandboxSpec();
  const updateSpec = useUpdateSandboxSpec();
  const rebuildSpec = useRebuildSandboxSpec();
  const isNew = spec === null;
  const initialForm = spec ? toFormState(spec) : EMPTY_OPENSANDBOX_SPEC_FORM;
  const [form, setForm] = useState<SandboxSpecFormState>(initialForm);

  const errors = validateOpenSandboxSpecForm(form, { isNew });
  const isDirty = JSON.stringify(form) !== JSON.stringify(initialForm);
  const isPending = createSpec.isPending || updateSpec.isPending;
  const canSubmit = Object.keys(errors).length === 0 && isDirty && !isPending;

  const setField =
    <K extends keyof SandboxSpecFormState>(key: K) =>
    (value: SandboxSpecFormState[K]) =>
      setForm((prev) => ({ ...prev, [key]: value }));

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (!canSubmit) {
      return;
    }
    const payload = buildSandboxSpecPayload(form);
    if (spec) {
      updateSpec.mutate({ name: spec.name, ...payload });
    } else {
      createSpec.mutate(
        { name: form.name.trim(), ...payload },
        {
          // The new spec's own page shows how its build goes.
          onSuccess: (created) =>
            navigate(`${sandboxSpecPath(created.name)}${search}`),
        },
      );
    }
  };

  return (
    <form
      onSubmit={handleSubmit}
      data-testid="super-admin-opensandbox-spec-form"
      className="flex max-w-2xl flex-col gap-4"
    >
      {spec ? <TemplateStatus build={spec.build} /> : null}
      <SettingsInput
        testId="super-admin-sandbox-spec-name"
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
        testId="super-admin-sandbox-spec-image"
        label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_IMAGE)}
        type="text"
        value={form.image}
        description={
          <p className="text-xs text-tertiary-alt">
            {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_IMAGE_DEFAULT_HINT, {
              image: defaultImage,
            })}
          </p>
        }
        onChange={setField("image")}
        showOptionalTag
        autoComplete="off"
      />
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
        <SettingsInput
          testId="super-admin-sandbox-spec-cpu-limit"
          label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_CPU)}
          type="text"
          value={form.cpuLimit}
          onChange={setField("cpuLimit")}
          error={
            errors.cpuLimit
              ? t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_CPU_INVALID)
              : undefined
          }
          autoComplete="off"
        />
        <SettingsInput
          testId="super-admin-sandbox-spec-memory-limit"
          label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_MEMORY)}
          type="text"
          value={form.memoryLimit}
          onChange={setField("memoryLimit")}
          error={
            errors.memoryLimit
              ? t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_SIZE_INVALID)
              : undefined
          }
          autoComplete="off"
        />
        <SettingsInput
          testId="super-admin-sandbox-spec-ephemeral-storage-limit"
          label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_DISK)}
          type="text"
          value={form.ephemeralStorageLimit}
          onChange={setField("ephemeralStorageLimit")}
          error={
            errors.ephemeralStorageLimit
              ? t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_SIZE_INVALID)
              : undefined
          }
          autoComplete="off"
        />
      </div>
      <SettingsInput
        testId="super-admin-sandbox-spec-working-dir"
        label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_WORKING_DIR)}
        type="text"
        value={form.workingDir}
        onChange={setField("workingDir")}
        showRequiredTag
        autoComplete="off"
      />
      <SettingsTextarea
        testId="super-admin-sandbox-spec-environment"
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
      <p className="text-xs text-tertiary-alt">
        {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_BUILD_HINT)}
      </p>
      <div className="flex items-center gap-2">
        <BrandButton
          testId="super-admin-sandbox-spec-form-submit"
          type="submit"
          variant="primary"
          isDisabled={!canSubmit}
        >
          {isNew
            ? t(I18nKey.SUPER_ADMIN$CREATE_SANDBOX_SPEC)
            : t(I18nKey.SETTINGS$SAVE_CHANGES)}
        </BrandButton>
        {spec ? (
          <BrandButton
            testId="super-admin-sandbox-spec-rebuild"
            type="button"
            variant="secondary"
            isDisabled={
              isDirty ||
              isPending ||
              rebuildSpec.isPending ||
              !spec.build ||
              spec.build.state === "building"
            }
            onClick={() => rebuildSpec.mutate(spec.name)}
          >
            {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_REBUILD)}
          </BrandButton>
        ) : null}
      </div>
    </form>
  );
}
