import React from "react";
import ReactDOM from "react-dom";
import { Trans, useTranslation } from "react-i18next";
import { Plus } from "lucide-react";
import type { SandboxSpec } from "#/api/sandbox-specs-service/sandbox-specs.types";
import { BrandButton } from "#/components/features/settings/brand-button";
import { OrgSandboxSpecForm } from "#/components/features/settings/sandbox-specs/org-sandbox-spec-form";
import { summarizeResources } from "#/components/features/super-admin/sandbox-spec-form";
import { OrgModal } from "#/components/shared/modals/org-modal";
import { useDeleteOrgSandboxSpec } from "#/hooks/mutation/use-org-sandbox-spec-mutations";
import { useOrgSandboxSpecs } from "#/hooks/query/use-org-sandbox-specs";
import { I18nKey } from "#/i18n/declaration";
import { createPermissionGuard } from "#/utils/org/permission-guard";
import { retrieveAxiosErrorMessage } from "#/utils/retrieve-axios-error-message";
import {
  settingsListContainerClassName,
  settingsListRowClassName,
  settingsListTableRowClassName,
} from "#/utils/settings-list-classes";
import { cn } from "#/utils/utils";

export const clientLoader = createPermissionGuard("edit_org_settings");

/** The list, or the form that creates a spec or edits the named one. */
type View = { mode: "list" } | { mode: "new" } | { mode: "edit"; name: string };

/**
 * Org admin page: the sandbox specs this organization's admins manage for it,
 * within the limits a Super Admin sets.
 */
export default function OrgSandboxSpecsScreen() {
  const { t } = useTranslation();
  const { data, isLoading, error } = useOrgSandboxSpecs();
  const deleteSpec = useDeleteOrgSandboxSpec();
  const [view, setView] = React.useState<View>({ mode: "list" });
  const [specToDelete, setSpecToDelete] = React.useState<SandboxSpec | null>(
    null,
  );

  const specs = data?.configs ?? [];
  const maxSpecs = data?.limits.max_specs ?? null;
  const atMaxSpecs = maxSpecs !== null && specs.length >= maxSpecs;
  const editedSpec =
    view.mode === "edit"
      ? specs.find((spec) => spec.name === view.name)
      : undefined;
  // Accessible name of a row button: the action and the spec it acts on.
  const actionLabel = (action: I18nKey, spec: SandboxSpec) =>
    t(I18nKey.SERVICE_ACCOUNTS$ACTION_LABEL, {
      action: t(action),
      name: spec.name,
    });

  if (data && (view.mode === "new" || editedSpec)) {
    return (
      <OrgSandboxSpecForm
        spec={editedSpec ?? null}
        limits={data.limits}
        onClose={() => setView({ mode: "list" })}
      />
    );
  }

  return (
    <div
      data-testid="org-sandbox-specs-settings"
      className="flex flex-col gap-4"
    >
      <div className="flex items-center justify-end gap-4">
        {atMaxSpecs && (
          <p
            data-testid="org-sandbox-specs-limit-reached"
            className="mr-auto text-xs text-tertiary-alt"
          >
            {t(I18nKey.ORG_SANDBOX_SPECS$LIMIT_REACHED, { max: maxSpecs })}
          </p>
        )}
        <BrandButton
          testId="add-org-sandbox-spec"
          type="button"
          variant="primary"
          className="shrink-0 whitespace-nowrap"
          isDisabled={!data || atMaxSpecs}
          onClick={() => setView({ mode: "new" })}
          startContent={<Plus size={14} />}
        >
          {t(I18nKey.SUPER_ADMIN$ADD_SANDBOX_SPEC)}
        </BrandButton>
      </div>

      {specToDelete &&
        ReactDOM.createPortal(
          <OrgModal
            testId="org-sandbox-spec-delete-confirm"
            title={t(I18nKey.SUPER_ADMIN$DELETE_SANDBOX_SPEC_TITLE)}
            description={
              <Trans
                i18nKey={I18nKey.SUPER_ADMIN$DELETE_SANDBOX_SPEC_CONFIRM}
                values={{ name: specToDelete.name }}
                components={{ name: <span className="text-white" /> }}
              />
            }
            primaryButtonText={t(I18nKey.BUTTON$DELETE)}
            secondaryButtonText={t(I18nKey.BUTTON$CANCEL)}
            primaryButtonTestId="confirm-button"
            secondaryButtonTestId="cancel-button"
            onPrimaryClick={() =>
              deleteSpec.mutate(
                { name: specToDelete.name },
                { onSettled: () => setSpecToDelete(null) },
              )
            }
            onClose={() => setSpecToDelete(null)}
            isLoading={deleteSpec.isPending}
          />,
          document.getElementById("portal-root") || document.body,
        )}

      <div className={settingsListContainerClassName}>
        {isLoading && (
          <div className="flex items-center justify-center p-8 text-muted">
            {t(I18nKey.HOME$LOADING)}
          </div>
        )}

        {!isLoading && error && (
          <div
            data-testid="org-sandbox-specs-error"
            className="flex items-center justify-center p-8 text-muted"
          >
            {retrieveAxiosErrorMessage(error) || t(I18nKey.ERROR$GENERIC)}
          </div>
        )}

        {data && specs.length === 0 && (
          <div className="flex items-center justify-center p-8 text-muted">
            {t(I18nKey.SUPER_ADMIN$EMPTY_SANDBOX_SPECS)}
          </div>
        )}

        {specs.length > 0 && (
          <ul data-testid="org-sandbox-specs-list">
            {specs.map((spec) => (
              <li
                key={spec.name}
                data-testid="org-sandbox-spec-item"
                className={settingsListTableRowClassName}
              >
                <div
                  className={cn(
                    settingsListRowClassName,
                    "justify-between gap-4",
                  )}
                >
                  <div className="flex min-w-0 items-center gap-3">
                    <span className="shrink-0 text-sm leading-5 text-white">
                      {spec.name}
                    </span>
                    <span
                      className="truncate text-xs text-muted"
                      title={spec.image}
                    >
                      {spec.image}
                    </span>
                    <span className="shrink-0 text-xs text-muted">
                      {summarizeResources(spec)}
                    </span>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <BrandButton
                      testId="edit-org-sandbox-spec"
                      ariaLabel={actionLabel(I18nKey.BUTTON$EDIT, spec)}
                      type="button"
                      variant="secondary"
                      className="h-7 min-h-7 px-2.5 text-xs"
                      onClick={() => setView({ mode: "edit", name: spec.name })}
                    >
                      {t(I18nKey.BUTTON$EDIT)}
                    </BrandButton>
                    <BrandButton
                      testId="delete-org-sandbox-spec"
                      ariaLabel={actionLabel(I18nKey.BUTTON$DELETE, spec)}
                      type="button"
                      variant="secondary"
                      className="h-7 min-h-7 px-2.5 text-xs"
                      onClick={() => setSpecToDelete(spec)}
                    >
                      {t(I18nKey.BUTTON$DELETE)}
                    </BrandButton>
                  </div>
                </div>
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}
