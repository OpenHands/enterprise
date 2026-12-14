import React from "react";
import { useTranslation } from "react-i18next";
import type {
  SandboxAccess,
  SandboxAccessSpec,
} from "#/api/sandbox-specs-service/org-sandbox-access-service.api";
import { BrandButton } from "#/components/features/settings/brand-button";
import { SettingsDropdownInput } from "#/components/features/settings/settings-dropdown-input";
import { HorizontalScrollFade } from "#/components/shared/horizontal-scroll-fade";
import { useUpdateOrgSandboxAccess } from "#/hooks/mutation/use-update-org-sandbox-access";
import { useOrgSandboxAccess } from "#/hooks/query/use-org-sandbox-access";
import { I18nKey } from "#/i18n/declaration";
import { createPermissionGuard } from "#/utils/org/permission-guard";
import { retrieveAxiosErrorMessage } from "#/utils/retrieve-axios-error-message";
import {
  settingsListContainerClassName,
  settingsListScrollFadeFromClassName,
  settingsListTableCellClassName,
  settingsListTableHeadClassName,
  settingsListTableHeaderCellClassName,
  settingsListTableMinWidthStyle,
  settingsListTableRowClassName,
} from "#/utils/settings-list-classes";
import { cn } from "#/utils/utils";

export const clientLoader = createPermissionGuard("edit_org_settings");

interface Draft {
  allowed: ReadonlySet<string>;
  defaultName: string | null;
}

/** What the page shows before any change: the saved choices. */
function savedDraft(access: SandboxAccess): Draft {
  return {
    allowed: new Set(
      access.specs.filter((spec) => spec.allowed).map((spec) => spec.id),
    ),
    defaultName: access.default_sandbox_spec_name,
  };
}

function sameDraft(a: Draft, b: Draft): boolean {
  return (
    a.defaultName === b.defaultName &&
    a.allowed.size === b.allowed.size &&
    [...a.allowed].every((id) => b.allowed.has(id))
  );
}

function SpecResources({ spec }: { spec: SandboxAccessSpec }) {
  const { t } = useTranslation();
  const parts = [
    spec.cpu && t(I18nKey.ORG_SANDBOX_ACCESS$CPU, { value: spec.cpu }),
    spec.memory,
  ].filter(Boolean);
  return (
    <span className="truncate text-xs text-muted">
      {parts.length > 0 ? parts.join(" · ") : "-"}
    </span>
  );
}

/**
 * Org admin page: which of the sandbox specs a Super Admin shared with this
 * organization its members may use, and the default. Specs themselves are
 * created, changed and deleted by Super Admins only.
 */
export default function OrgSandboxAccessScreen() {
  const { t } = useTranslation();
  const { data, isLoading, error } = useOrgSandboxAccess();
  const save = useUpdateOrgSandboxAccess();
  const [draft, setDraft] = React.useState<Draft | null>(null);

  // Start over from what the server holds whenever it changes (load, save).
  React.useEffect(() => {
    if (data) setDraft(savedDraft(data));
  }, [data]);

  const specs = data?.specs ?? [];
  const current = draft ?? (data ? savedDraft(data) : null);
  const isDirty = !!data && !!current && !sameDraft(current, savedDraft(data));
  const noneAllowed = !!current && current.allowed.size === 0;
  const defaultMissing =
    !!current &&
    (current.defaultName === null || !current.allowed.has(current.defaultName));
  const canSave = isDirty && !noneAllowed && !defaultMissing && !save.isPending;

  const toggle = (id: string) =>
    setDraft((prev) => {
      if (!prev) return prev;
      const allowed = new Set(prev.allowed);
      if (allowed.has(id)) allowed.delete(id);
      else allowed.add(id);
      return { ...prev, allowed };
    });

  const handleSave = () => {
    if (!data || !current || !canSave) return;
    const keepAllowAll =
      !data.restricted && specs.every((spec) => current.allowed.has(spec.id));
    save.mutate({
      // A default-only edit keeps an unrestricted policy open to future grants.
      allowed_sandbox_spec_names: keepAllowAll
        ? null
        : specs.map((spec) => spec.id).filter((id) => current.allowed.has(id)),
      default_sandbox_spec_name: current.defaultName,
    });
  };

  return (
    <div
      data-testid="org-sandbox-access-settings"
      className="flex flex-col gap-4"
    >
      <p className="text-sm text-tertiary-alt">
        {t(I18nKey.ORG_SANDBOX_ACCESS$DESCRIPTION)}
      </p>

      <div
        className={cn(
          settingsListContainerClassName,
          settingsListScrollFadeFromClassName,
        )}
      >
        {isLoading && (
          <div className="flex items-center justify-center p-8 text-muted">
            {t(I18nKey.HOME$LOADING)}
          </div>
        )}

        {!isLoading && error && (
          <div
            data-testid="org-sandbox-access-error"
            role="alert"
            className="flex items-center justify-center p-8 text-muted"
          >
            {retrieveAxiosErrorMessage(error) || t(I18nKey.ERROR$GENERIC)}
          </div>
        )}

        {data && specs.length === 0 && (
          <div
            data-testid="org-sandbox-access-empty"
            className="flex items-center justify-center p-8 text-muted"
          >
            {t(I18nKey.ORG_SANDBOX_ACCESS$EMPTY)}
          </div>
        )}

        {current && specs.length > 0 && (
          <HorizontalScrollFade>
            <table
              data-testid="org-sandbox-access-table"
              className="w-full table-fixed"
              style={settingsListTableMinWidthStyle(3)}
            >
              <caption className="sr-only">
                {t(I18nKey.SETTINGS$NAV_SANDBOX_ACCESS)}
              </caption>
              <thead className={settingsListTableHeadClassName}>
                <tr>
                  <th
                    scope="col"
                    className={cn(settingsListTableHeaderCellClassName, "w-28")}
                  >
                    {t(I18nKey.ORG_SANDBOX_ACCESS$COLUMN_ALLOWED)}
                  </th>
                  <th
                    scope="col"
                    className={settingsListTableHeaderCellClassName}
                  >
                    {t(I18nKey.ORG_SANDBOX_ACCESS$COLUMN_SPEC)}
                  </th>
                  <th
                    scope="col"
                    className={cn(settingsListTableHeaderCellClassName, "w-40")}
                  >
                    {t(I18nKey.ORG_SANDBOX_ACCESS$COLUMN_RESOURCES)}
                  </th>
                </tr>
              </thead>
              <tbody>
                {specs.map((spec) => {
                  const checkboxId = `org-sandbox-access-allow-${spec.id}`;
                  const lockedId = `${checkboxId}-locked`;
                  const isDefault = current.defaultName === spec.id;
                  const checked = current.allowed.has(spec.id);
                  // The default must stay allowed: choose another default first.
                  const locked = isDefault && checked;
                  return (
                    <tr
                      key={spec.id}
                      data-testid="org-sandbox-access-row"
                      className={settingsListTableRowClassName}
                    >
                      <td className={settingsListTableCellClassName}>
                        <input
                          id={checkboxId}
                          type="checkbox"
                          data-testid={checkboxId}
                          className="h-4 w-4 accent-white"
                          checked={checked}
                          disabled={locked || save.isPending}
                          aria-describedby={locked ? lockedId : undefined}
                          onChange={() => toggle(spec.id)}
                        />
                      </td>
                      <td className={settingsListTableCellClassName}>
                        <div className="flex min-w-0 flex-col">
                          <div className="flex min-w-0 items-center gap-2">
                            <label
                              htmlFor={checkboxId}
                              className="truncate text-white"
                              title={spec.id}
                            >
                              {spec.display_name}
                            </label>
                            {isDefault && (
                              <span className="shrink-0 rounded-full border border-[var(--oh-border)] px-2 text-[11px] leading-4 text-tertiary-alt">
                                {t(I18nKey.ORG_SANDBOX_ACCESS$DEFAULT_BADGE)}
                              </span>
                            )}
                          </div>
                          {locked && (
                            <span
                              id={lockedId}
                              data-testid="org-sandbox-access-default-locked"
                              className="truncate text-xs text-tertiary-alt"
                            >
                              {t(I18nKey.ORG_SANDBOX_ACCESS$DEFAULT_LOCKED)}
                            </span>
                          )}
                        </div>
                      </td>
                      <td className={settingsListTableCellClassName}>
                        <SpecResources spec={spec} />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </HorizontalScrollFade>
        )}
      </div>

      {current && specs.length > 0 && (
        <div className="flex w-full flex-col gap-2">
          <SettingsDropdownInput
            testId="org-sandbox-access-default"
            name="org-sandbox-access-default"
            label={t(I18nKey.ORG$DEFAULT_SANDBOX_SPEC)}
            placeholder={t(I18nKey.ORG_SANDBOX_ACCESS$DEFAULT_PLACEHOLDER)}
            items={specs
              .filter((spec) => current.allowed.has(spec.id))
              .map((spec) => ({ key: spec.id, label: spec.display_name }))}
            selectedKey={current.defaultName}
            isDisabled={save.isPending}
            required
            onSelectionChange={(key) =>
              setDraft((prev) =>
                prev
                  ? { ...prev, defaultName: key === null ? null : String(key) }
                  : prev,
              )
            }
            wrapperClassName="w-full min-w-0"
          />
          <p className="text-xs text-tertiary-alt">
            {t(I18nKey.ORG$DEFAULT_SANDBOX_SPEC_HINT)}
          </p>
          {isDirty && (noneAllowed || defaultMissing) && (
            <p
              data-testid="org-sandbox-access-invalid"
              role="status"
              className="text-xs text-[var(--oh-color-danger)]"
            >
              {t(
                noneAllowed
                  ? I18nKey.ORG_SANDBOX_ACCESS$NONE_ALLOWED
                  : I18nKey.ORG_SANDBOX_ACCESS$DEFAULT_REQUIRED,
              )}
            </p>
          )}
        </div>
      )}

      {current && specs.length > 0 && (
        <div className="flex justify-end">
          <BrandButton
            testId="org-sandbox-access-save"
            type="button"
            variant="primary"
            isDisabled={!canSave}
            onClick={handleSave}
          >
            {t(I18nKey.SETTINGS$SAVE_CHANGES)}
          </BrandButton>
        </div>
      )}
    </div>
  );
}
