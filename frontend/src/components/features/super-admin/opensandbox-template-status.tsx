import { useTranslation } from "react-i18next";
import type { SandboxSpecBuild } from "#/api/sandbox-specs-service/sandbox-specs.types";
import { I18nKey } from "#/i18n/declaration";
import { cn } from "#/utils/utils";

const STATES = {
  building: {
    color: "text-[var(--oh-muted)]",
    label: I18nKey.SUPER_ADMIN$SANDBOX_SPEC_BUILD_BUILDING,
    detail: I18nKey.SUPER_ADMIN$SANDBOX_SPEC_BUILD_BUILDING_DETAIL,
  },
  ready: {
    color: "text-success",
    label: I18nKey.SUPER_ADMIN$SANDBOX_SPEC_BUILD_READY,
    detail: I18nKey.SUPER_ADMIN$SANDBOX_SPEC_BUILD_READY_DETAIL,
  },
  failed: {
    color: "text-red-400",
    label: I18nKey.SUPER_ADMIN$SANDBOX_SPEC_BUILD_FAILED,
    detail: I18nKey.SUPER_ADMIN$SANDBOX_SPEC_BUILD_FAILED_DETAIL,
  },
};

interface TemplateStatusProps {
  /** Null before the first build starts, which happens within a minute. */
  build: SandboxSpecBuild | null | undefined;
}

/** One word on the template of an OpenSandbox spec, for the spec list. */
export function TemplateStatusLabel({ build }: TemplateStatusProps) {
  const { t } = useTranslation();
  const { color, label } = STATES[build?.state ?? "building"];
  return (
    <span className={color} title={build?.error ?? undefined}>
      {t(label)}
    </span>
  );
}

/** How the template of an OpenSandbox spec stands, and what sandboxes use. */
export function TemplateStatus({ build }: TemplateStatusProps) {
  const { t } = useTranslation();
  const { color, detail } = STATES[build?.state ?? "building"];
  const sandboxesUse = build?.sandboxes_use ?? null;
  return (
    <div
      data-testid="super-admin-sandbox-spec-build"
      className={cn("flex flex-col gap-1 text-sm", color)}
    >
      <p>
        {t(detail)}{" "}
        {sandboxesUse === "previous"
          ? t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_BUILD_USES_PREVIOUS)
          : null}
        {sandboxesUse === null
          ? t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_BUILD_USES_NONE)
          : null}
      </p>
      {build?.error ? (
        <p className="text-xs break-words whitespace-pre-wrap">{build.error}</p>
      ) : null}
    </div>
  );
}
