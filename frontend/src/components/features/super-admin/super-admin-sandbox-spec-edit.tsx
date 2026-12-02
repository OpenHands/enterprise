import { type FormEvent, useState } from "react";
import { useTranslation } from "react-i18next";
import { useNavigate, useParams } from "react-router";
import { FaChevronLeft } from "react-icons/fa6";
import { SettingsSwitch } from "#/components/features/settings/settings-switch";
import {
  useCreateSandboxSpec,
  useUpdateSandboxSpec,
} from "#/hooks/mutation/use-sandbox-spec-mutations";
import { useSuperAdminSandboxSpecs } from "#/hooks/query/use-super-admin-sandbox-specs";
import type { SandboxSpec } from "#/api/sandbox-specs-service/sandbox-specs.types";
import { cn } from "#/utils/utils";
import { I18nKey } from "#/i18n/declaration";
import { SUPER_ADMIN_PATHS } from "#/constants/super-admin-nav";
import {
  BrandButton,
  SettingsInput,
  SettingsTextarea,
  SuperAdminPageHeader,
} from "./super-admin-chrome";
import {
  EMPTY_SANDBOX_SPEC_FORM,
  type SandboxSpecFormErrors,
  type SandboxSpecFormState,
  buildSandboxSpecPayload,
  toFormState,
  validateSandboxSpecForm,
} from "./sandbox-spec-form";

function SectionTitle({ children }: { children: string }) {
  return <h3 className="text-sm font-semibold text-white">{children}</h3>;
}

function SandboxSpecForm({ runtime }: { runtime: SandboxSpec | null }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const createRuntime = useCreateSandboxSpec();
  const updateRuntime = useUpdateSandboxSpec();
  const isNew = runtime === null;
  const initialForm = runtime ? toFormState(runtime) : EMPTY_SANDBOX_SPEC_FORM;
  const [form, setForm] = useState<SandboxSpecFormState>(initialForm);

  const errors = validateSandboxSpecForm(form, { isNew });
  const isDirty = JSON.stringify(form) !== JSON.stringify(initialForm);
  const isPending = createRuntime.isPending || updateRuntime.isPending;
  const canSubmit = Object.keys(errors).length === 0 && isDirty;

  const setField =
    <K extends keyof SandboxSpecFormState>(key: K) =>
    (value: SandboxSpecFormState[K]) =>
      setForm((prev) => ({ ...prev, [key]: value }));

  // A missing value only disables Save; a malformed one is explained.
  const fieldError = (
    key: Exclude<keyof SandboxSpecFormErrors, "environmentLine">,
    messages: { invalid?: string; integer?: string },
  ) => {
    const kind = errors[key];
    return kind && kind !== "required" ? messages[kind] : undefined;
  };
  const integerMessage = t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_INTEGER_INVALID);

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (!canSubmit) {
      return;
    }
    const payload = buildSandboxSpecPayload(form);
    if (isNew) {
      createRuntime.mutate(
        { name: form.name.trim(), ...payload },
        {
          onSuccess: () => navigate(SUPER_ADMIN_PATHS.sandboxSpecs),
        },
      );
    } else {
      updateRuntime.mutate({ name: runtime.name, ...payload });
    }
  };

  return (
    <form
      onSubmit={handleSubmit}
      data-testid="super-admin-sandbox-spec-form"
      className="flex max-w-2xl flex-col gap-6"
    >
      {runtime?.source === "file" ? (
        <p
          data-testid="super-admin-sandbox-spec-configmap-hint"
          className="text-xs text-tertiary-alt"
        >
          {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_EDIT_CONFIGMAP_HINT)}
        </p>
      ) : null}
      <div className="flex flex-col gap-4">
        <SettingsInput
          testId="super-admin-sandbox-spec-name"
          label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_NAME)}
          type="text"
          value={form.name}
          isDisabled={!isNew}
          onChange={setField("name")}
          error={fieldError("name", {
            invalid: t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_NAME_INVALID),
          })}
          showRequiredTag={isNew}
          autoComplete="off"
        />
        <SettingsInput
          testId="super-admin-sandbox-spec-image"
          label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_IMAGE)}
          type="text"
          value={form.image}
          onChange={setField("image")}
          showRequiredTag
          autoComplete="off"
        />
        <SettingsTextarea
          testId="super-admin-sandbox-spec-image-pull-secrets"
          label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_IMAGE_PULL_SECRETS)}
          value={form.imagePullSecrets}
          description={
            <p className="text-xs text-tertiary-alt">
              {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_IMAGE_PULL_SECRETS_HINT)}
            </p>
          }
          onChange={setField("imagePullSecrets")}
          rows={2}
          showOptionalTag
        />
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
          testId="super-admin-sandbox-spec-command"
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
          testId="super-admin-sandbox-spec-args"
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
      </div>

      <div className="flex flex-col gap-4">
        <SectionTitle>
          {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_RESOURCES)}
        </SectionTitle>
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <SettingsInput
            testId="super-admin-sandbox-spec-cpu-request"
            label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_CPU_REQUEST)}
            type="text"
            placeholder="500m"
            value={form.cpuRequest}
            onChange={setField("cpuRequest")}
            showOptionalTag
            autoComplete="off"
          />
          <SettingsInput
            testId="super-admin-sandbox-spec-cpu-limit"
            label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_CPU_LIMIT)}
            type="text"
            placeholder="2"
            value={form.cpuLimit}
            onChange={setField("cpuLimit")}
            showOptionalTag
            autoComplete="off"
          />
          <SettingsInput
            testId="super-admin-sandbox-spec-memory-request"
            label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_MEMORY_REQUEST)}
            type="text"
            placeholder="2Gi"
            value={form.memoryRequest}
            onChange={setField("memoryRequest")}
            showOptionalTag
            autoComplete="off"
          />
          <SettingsInput
            testId="super-admin-sandbox-spec-memory-limit"
            label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_MEMORY_LIMIT)}
            type="text"
            placeholder="4Gi"
            value={form.memoryLimit}
            onChange={setField("memoryLimit")}
            showOptionalTag
            autoComplete="off"
          />
          <SettingsInput
            testId="super-admin-sandbox-spec-ephemeral-storage-request"
            label={t(
              I18nKey.SUPER_ADMIN$SANDBOX_SPEC_EPHEMERAL_STORAGE_REQUEST,
            )}
            type="text"
            placeholder="10Gi"
            value={form.ephemeralStorageRequest}
            onChange={setField("ephemeralStorageRequest")}
            showOptionalTag
            autoComplete="off"
          />
          <SettingsInput
            testId="super-admin-sandbox-spec-ephemeral-storage-limit"
            label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_EPHEMERAL_STORAGE_LIMIT)}
            type="text"
            placeholder="10Gi"
            value={form.ephemeralStorageLimit}
            onChange={setField("ephemeralStorageLimit")}
            showOptionalTag
            autoComplete="off"
          />
        </div>
        <p className="text-xs text-tertiary-alt">
          {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_RESOURCES_HINT)}
        </p>
      </div>

      <div className="flex flex-col gap-4">
        <SectionTitle>
          {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_LIFECYCLE)}
        </SectionTitle>
        <SettingsInput
          testId="super-admin-sandbox-spec-idle-seconds"
          label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_IDLE_SECONDS)}
          type="text"
          value={form.idleSeconds}
          description={
            <p className="text-xs text-tertiary-alt">
              {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_IDLE_SECONDS_HINT)}
            </p>
          }
          onChange={setField("idleSeconds")}
          error={fieldError("idleSeconds", { integer: integerMessage })}
          showOptionalTag
          autoComplete="off"
        />
        <SettingsInput
          testId="super-admin-sandbox-spec-count"
          label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_COUNT)}
          type="text"
          placeholder="0"
          value={form.count}
          description={
            <p className="text-xs text-tertiary-alt">
              {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_COUNT_HINT)}
            </p>
          }
          onChange={setField("count")}
          error={fieldError("count", { integer: integerMessage })}
          showOptionalTag
          autoComplete="off"
        />
        <SettingsInput
          testId="super-admin-sandbox-spec-persistent-storage-size"
          label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_PERSISTENT_STORAGE_SIZE)}
          type="text"
          placeholder="10Gi"
          value={form.persistentStorageSize}
          description={
            <p className="text-xs text-tertiary-alt">
              {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_PERSISTENT_STORAGE_SIZE_HINT)}
            </p>
          }
          onChange={setField("persistentStorageSize")}
          showOptionalTag
          autoComplete="off"
        />
        <SettingsSwitch
          testId="super-admin-sandbox-spec-fuse-s3-mount"
          isToggled={form.fuseS3Mount}
          onToggle={setField("fuseS3Mount")}
          hint={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_FUSE_S3_MOUNT_HINT)}
        >
          {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_FUSE_S3_MOUNT)}
        </SettingsSwitch>
      </div>

      <div className="flex flex-col gap-4">
        <SectionTitle>
          {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_SECURITY)}
        </SectionTitle>
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
          <SettingsInput
            testId="super-admin-sandbox-spec-run-as-user"
            label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_RUN_AS_USER)}
            type="text"
            value={form.runAsUser}
            onChange={setField("runAsUser")}
            error={fieldError("runAsUser", { integer: integerMessage })}
            showOptionalTag
            autoComplete="off"
          />
          <SettingsInput
            testId="super-admin-sandbox-spec-run-as-group"
            label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_RUN_AS_GROUP)}
            type="text"
            value={form.runAsGroup}
            onChange={setField("runAsGroup")}
            error={fieldError("runAsGroup", { integer: integerMessage })}
            showOptionalTag
            autoComplete="off"
          />
          <SettingsInput
            testId="super-admin-sandbox-spec-fs-group"
            label={t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_FS_GROUP)}
            type="text"
            value={form.fsGroup}
            onChange={setField("fsGroup")}
            error={fieldError("fsGroup", { integer: integerMessage })}
            showOptionalTag
            autoComplete="off"
          />
        </div>
      </div>

      <p className="text-xs text-tertiary-alt">
        {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_PROPAGATION_HINT)}
      </p>
      <BrandButton
        testId="super-admin-sandbox-spec-form-submit"
        type="submit"
        variant="primary"
        className="self-start"
        isDisabled={!canSubmit || isPending}
      >
        {isNew
          ? t(I18nKey.SUPER_ADMIN$CREATE_SANDBOX_SPEC)
          : t(I18nKey.SETTINGS$SAVE_CHANGES)}
      </BrandButton>
    </form>
  );
}

/** Super Admin page that creates a sandbox spec (`/super-admin/sandbox-specs/new`)
 * or edits one (`/super-admin/sandbox-specs/edit/{name}`). */
export function SuperAdminSandboxSpecEdit() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { name } = useParams<{ name: string }>();
  const isNew = name === undefined;
  const { data, isLoading, isError } = useSuperAdminSandboxSpecs();
  const runtime = isNew ? null : data?.find((item) => item.name === name);

  return (
    <div
      className="flex flex-col gap-4"
      data-testid="super-admin-sandbox-spec-edit"
    >
      <button
        type="button"
        data-testid="super-admin-sandbox-spec-edit-back"
        onClick={() => navigate(SUPER_ADMIN_PATHS.sandboxSpecs)}
        className={cn(
          "inline-flex w-fit shrink-0 items-center gap-1.5",
          "text-xs font-medium text-[var(--oh-muted)] hover:text-white",
          "transition-colors",
        )}
      >
        <FaChevronLeft size={10} aria-hidden="true" />
        {t(I18nKey.SUPER_ADMIN$BACK_TO_SANDBOX_SPECS)}
      </button>
      <SuperAdminPageHeader
        title={
          isNew
            ? t(I18nKey.SUPER_ADMIN$ADD_SANDBOX_SPEC)
            : t(I18nKey.SUPER_ADMIN$EDIT_SANDBOX_SPEC)
        }
        subtitle={isNew ? "" : (name ?? "")}
      />
      {isNew ? <SandboxSpecForm runtime={null} /> : null}
      {!isNew && isLoading ? (
        <p className="text-sm text-[var(--oh-muted)]">
          {t(I18nKey.SUPER_ADMIN$LOADING)}
        </p>
      ) : null}
      {!isNew && isError ? (
        <p className="text-sm text-red-400">
          {t(I18nKey.SUPER_ADMIN$LOAD_ERROR)}
        </p>
      ) : null}
      {!isNew && data && !runtime ? (
        <p
          data-testid="super-admin-sandbox-spec-not-found"
          className="text-sm text-red-400"
        >
          {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_NOT_FOUND)}
        </p>
      ) : null}
      {runtime ? (
        <SandboxSpecForm key={JSON.stringify(runtime)} runtime={runtime} />
      ) : null}
    </div>
  );
}
