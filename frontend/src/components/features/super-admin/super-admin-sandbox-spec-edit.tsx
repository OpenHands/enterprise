import { type FormEvent, useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { useLocation, useNavigate, useParams } from "react-router";
import { FaChevronLeft } from "react-icons/fa6";
import { SettingsSwitch } from "#/components/features/settings/settings-switch";
import {
  useCreateSandboxSpec,
  useUpdateSandboxSpec,
} from "#/hooks/mutation/use-sandbox-spec-mutations";
import { useSandboxSpecTest } from "#/hooks/query/use-sandbox-spec-test";
import {
  useSuperAdminEgressGroups,
  useSuperAdminSandboxSpecs,
} from "#/hooks/query/use-super-admin-sandbox-specs";
import type {
  SandboxSpec,
  SandboxSpecTest,
  SandboxSpecTestReason,
} from "#/api/sandbox-specs-service/sandbox-specs.types";
import { useSandboxSpecProvider } from "#/hooks/use-sandbox-spec-provider";
import { cn } from "#/utils/utils";
import { I18nKey } from "#/i18n/declaration";
import { SUPER_ADMIN_PATHS } from "#/constants/super-admin-nav";
import {
  BrandButton,
  SettingsInput,
  SettingsTextarea,
  SuperAdminPageHeader,
} from "./super-admin-chrome";
import { OpenSandboxSpecForm } from "./opensandbox-spec-form";
import {
  EMPTY_SANDBOX_SPEC_FORM,
  type SandboxSpecFormErrors,
  type SandboxSpecFormState,
  buildSandboxSpecPayload,
  toFormState,
  validateSandboxSpecForm,
} from "./sandbox-spec-form";
import { sandboxSpecPath } from "./super-admin-sandbox-specs";

const TEST_FAILURE_MESSAGES: Record<SandboxSpecTestReason, I18nKey> = {
  image_not_found: I18nKey.SUPER_ADMIN$SANDBOX_SPEC_TEST_IMAGE_NOT_FOUND,
  permission_denied: I18nKey.SUPER_ADMIN$SANDBOX_SPEC_TEST_PERMISSION_DENIED,
  invalid_resources: I18nKey.SUPER_ADMIN$SANDBOX_SPEC_TEST_INVALID_RESOURCES,
  timeout: I18nKey.SUPER_ADMIN$SANDBOX_SPEC_TEST_TIMEOUT,
  unknown: I18nKey.SUPER_ADMIN$SANDBOX_SPEC_TEST_UNKNOWN,
};

type SandboxSpecTestControls = ReturnType<typeof useSandboxSpecTest>;

function SectionTitle({ children }: { children: string }) {
  return <h3 className="text-sm font-semibold text-white">{children}</h3>;
}

function SandboxSpecTestResult({ result }: { result: SandboxSpecTest }) {
  const { t } = useTranslation();
  const testId = "super-admin-sandbox-spec-test-result";

  if (result.status === "starting") {
    return (
      <p data-testid={testId} className="text-sm text-[var(--oh-muted)]">
        {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_TEST_STARTING)}
      </p>
    );
  }
  if (result.status === "passed") {
    return (
      <p data-testid={testId} className="text-sm text-success">
        {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_TEST_PASSED)}
      </p>
    );
  }
  return (
    <div data-testid={testId} className="flex flex-col gap-1 text-red-400">
      <p className="text-sm">
        {t(TEST_FAILURE_MESSAGES[result.reason ?? "unknown"])}
      </p>
      {result.detail ? (
        <p className="text-xs break-words whitespace-pre-wrap">
          {result.detail}
        </p>
      ) : null}
    </div>
  );
}

/** Picks the spec's egress group from runtime-api's catalog. Hidden when the
 * deployment has none, unless the spec already names one. */
function EgressGroupField({
  value,
  onChange,
  error,
}: {
  value: string;
  onChange: (value: string) => void;
  error?: string;
}) {
  const { t } = useTranslation();
  const { data, isSuccess } = useSuperAdminEgressGroups();
  const groups = data?.supported ? data.groups : [];
  if (groups.length === 0 && !value) {
    return null;
  }
  const showCurrentGroup = Boolean(value) && !groups.includes(value);
  const showNotConfigured = isSuccess && data?.supported === true;
  const labelKey = data?.label_key ?? "sandbox.openhands.dev/egress-group";

  return (
    <div className="flex flex-col gap-4">
      <SectionTitle>{t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_NETWORK)}</SectionTitle>
      <label className="flex w-full flex-col gap-1.5 text-sm">
        <span className="text-white">
          {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_EGRESS_GROUP)}
        </span>
        <select
          data-testid="super-admin-sandbox-spec-egress-group"
          className="rounded-lg border border-[var(--oh-border)] bg-[var(--oh-surface)] px-3 py-2 text-foreground"
          value={value}
          onChange={(event) => onChange(event.target.value)}
        >
          <option value="">
            {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_EGRESS_GROUP_NONE)}
          </option>
          {groups.map((group) => (
            <option key={group} value={group}>
              {group}
            </option>
          ))}
          {showCurrentGroup ? (
            <option value={value}>
              {showNotConfigured
                ? t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_EGRESS_GROUP_UNKNOWN, {
                    group: value,
                  })
                : value}
            </option>
          ) : null}
        </select>
        <span className="text-xs text-tertiary-alt">
          {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_EGRESS_GROUP_HINT, {
            label: value ? `${labelKey}=${value}` : labelKey,
          })}
        </span>
        {error ? (
          <span
            data-testid="super-admin-sandbox-spec-egress-group-error"
            className="text-xs text-red-400"
          >
            {error}
          </span>
        ) : null}
      </label>
    </div>
  );
}

function SandboxSpecForm({
  runtime,
  test,
}: {
  runtime: SandboxSpec | null;
  test: SandboxSpecTestControls;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { search } = useSandboxSpecProvider();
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
    messages: {
      invalid?: string;
      integer?: string;
      warm?: string;
      fuse?: string;
    },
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
          // The new spec's own page tests it and shows how that went.
          onSuccess: (created) =>
            navigate(`${sandboxSpecPath(created.name)}${search}`, {
              state: { runTest: true },
            }),
        },
      );
    } else {
      updateRuntime.mutate(
        { name: runtime.name, ...payload },
        { onSuccess: () => test.start(runtime.name) },
      );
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

      <EgressGroupField
        value={form.egressGroup}
        onChange={setField("egressGroup")}
        error={fieldError("egressGroup", {
          warm: t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_EGRESS_GROUP_WARM_INVALID),
          fuse: t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_EGRESS_GROUP_FUSE_INVALID),
        })}
      />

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
      <div className="flex items-center gap-2">
        <BrandButton
          testId="super-admin-sandbox-spec-form-submit"
          type="submit"
          variant="primary"
          isDisabled={!canSubmit || isPending}
        >
          {isNew
            ? t(I18nKey.SUPER_ADMIN$CREATE_SANDBOX_SPEC)
            : t(I18nKey.SETTINGS$SAVE_CHANGES)}
        </BrandButton>
        {/* The test starts the saved spec, not what the form holds. */}
        {runtime ? (
          <BrandButton
            testId="super-admin-sandbox-spec-test"
            type="button"
            variant="secondary"
            isDisabled={isDirty || isPending || test.isRunning}
            onClick={() => test.start(runtime.name)}
          >
            {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_TEST)}
          </BrandButton>
        ) : null}
      </div>
      {test.result ? <SandboxSpecTestResult result={test.result} /> : null}
    </form>
  );
}

/** Super Admin page that creates a sandbox spec (`/super-admin/sandbox-specs/new`)
 * or edits one (`/super-admin/sandbox-specs/edit/{name}`). */
export function SuperAdminSandboxSpecEdit() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const location = useLocation();
  const { name } = useParams<{ name: string }>();
  const isNew = name === undefined;
  const { search } = useSandboxSpecProvider();
  const { data, isLoading, isError } = useSuperAdminSandboxSpecs();
  const runtime = data?.configs.find((item) => item.name === name) ?? null;
  // A build that moves on must not reset what the form holds.
  const { build, ...saved } = runtime ?? {};
  // Held here because the form below is replaced whenever its spec is saved.
  const test = useSandboxSpecTest(name);

  // A create lands here asking for a test. The request is cleared so that
  // reloading or coming back to this page does not test again.
  const runTest = Boolean(location.state?.runTest);
  useEffect(() => {
    if (name && runTest) {
      navigate(`${location.pathname}${search}`, { replace: true, state: null });
      test.start(name);
    }
  }, [name, runTest]);

  return (
    <div
      className="flex flex-col gap-4"
      data-testid="super-admin-sandbox-spec-edit"
    >
      <button
        type="button"
        data-testid="super-admin-sandbox-spec-edit-back"
        onClick={() => navigate(`${SUPER_ADMIN_PATHS.sandboxSpecs}${search}`)}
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
      {isLoading ? (
        <p className="text-sm text-[var(--oh-muted)]">
          {t(I18nKey.SUPER_ADMIN$LOADING)}
        </p>
      ) : null}
      {isError ? (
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
      {data?.provider === "opensandbox" && (isNew || runtime) ? (
        <OpenSandboxSpecForm
          key={JSON.stringify(saved)}
          spec={runtime}
          defaultImage={data.default_image ?? ""}
        />
      ) : null}
      {data?.provider === "remote" && (isNew || runtime) ? (
        <SandboxSpecForm
          key={JSON.stringify(saved)}
          runtime={runtime}
          test={test}
        />
      ) : null}
    </div>
  );
}
