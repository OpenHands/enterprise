import { useMemo, useState } from "react";
import { Trans, useTranslation } from "react-i18next";
import { useNavigate } from "react-router";
import { Plus } from "lucide-react";
import { OrgModal } from "#/components/shared/modals/org-modal";
import { useDeleteSandboxSpec } from "#/hooks/mutation/use-sandbox-spec-mutations";
import { useSuperAdminSandboxSpecs } from "#/hooks/query/use-super-admin-sandbox-specs";
import type { SandboxSpec } from "#/api/sandbox-specs-service/sandbox-specs.types";
import LinkExternalIcon from "#/icons/link-external.svg?react";
import { I18nKey } from "#/i18n/declaration";
import {
  SUPER_ADMIN_NAV_ITEMS,
  SUPER_ADMIN_PATHS,
} from "#/constants/super-admin-nav";
import {
  BrandButton,
  SuperAdminPageHeader,
  SuperAdminRowMenu,
  SuperAdminTable,
} from "./super-admin-chrome";
import { summarizeResources } from "./sandbox-spec-form";

const CUSTOM_IMAGE_DOCS_URL =
  "https://docs.openhands.dev/enterprise/custom-sandbox-images/building-custom-images";

const navCopy = () =>
  SUPER_ADMIN_NAV_ITEMS.find(
    (item) => item.to === SUPER_ADMIN_PATHS.sandboxSpecs,
  ) ?? SUPER_ADMIN_NAV_ITEMS[0];

export const sandboxSpecPath = (name: string) =>
  `${SUPER_ADMIN_PATHS.sandboxSpecs}/edit/${encodeURIComponent(name)}`;

export const sandboxSpecPermissionsPath = (name: string) =>
  `${SUPER_ADMIN_PATHS.sandboxSpecs}/permissions/${encodeURIComponent(name)}`;

export function SuperAdminSandboxSpecs() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const copy = navCopy();
  const { data, isLoading, isError } = useSuperAdminSandboxSpecs();
  const deleteRuntime = useDeleteSandboxSpec();
  const [runtimeToDelete, setRuntimeToDelete] = useState<SandboxSpec | null>(
    null,
  );

  const runtimes = useMemo(() => data ?? [], [data]);
  const hasConfigMapRuntimes = runtimes.some((row) => row.source === "file");

  const confirmDelete = () => {
    if (!runtimeToDelete) {
      return;
    }
    deleteRuntime.mutate(
      { name: runtimeToDelete.name },
      { onSuccess: () => setRuntimeToDelete(null) },
    );
  };

  return (
    <div
      className="flex flex-col gap-4"
      data-testid="super-admin-sandbox-specs"
    >
      <SuperAdminPageHeader
        title={t(copy.text)}
        subtitle={
          <>
            {t(copy.subtitle)}{" "}
            <a
              data-testid="super-admin-sandbox-specs-docs-link"
              href={CUSTOM_IMAGE_DOCS_URL}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1 underline underline-offset-2"
            >
              {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_IMAGE_DOCS_LINK)}
              <LinkExternalIcon
                width={12}
                height={12}
                color="currentColor"
                aria-hidden="true"
              />
            </a>
          </>
        }
        action={
          <BrandButton
            type="button"
            variant="primary"
            testId="super-admin-add-sandbox-spec"
            startContent={<Plus className="h-4 w-4" />}
            onClick={() => navigate(`${SUPER_ADMIN_PATHS.sandboxSpecs}/new`)}
          >
            {t(I18nKey.SUPER_ADMIN$ADD_SANDBOX_SPEC)}
          </BrandButton>
        }
      />
      {hasConfigMapRuntimes ? (
        <p
          data-testid="super-admin-sandbox-specs-configmap-notice"
          className="text-xs text-tertiary-alt"
        >
          {t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_CONFIGMAP_NOTICE)}
        </p>
      ) : null}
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
      <SuperAdminTable<SandboxSpec>
        testId="super-admin-sandbox-specs-table"
        rows={runtimes}
        getRowKey={(row) => row.name}
        empty={t(I18nKey.SUPER_ADMIN$EMPTY_SANDBOX_SPECS)}
        columns={[
          {
            key: "name",
            header: t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_NAME),
            className: "w-[18%]",
            render: (row) => <span className="block truncate">{row.name}</span>,
          },
          {
            key: "image",
            header: t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_IMAGE),
            className: "w-[30%]",
            render: (row) => (
              <span className="block truncate" title={row.image}>
                {row.image}
              </span>
            ),
          },
          {
            key: "resources",
            header: t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_COL_RESOURCES),
            className: "w-[14%]",
            render: (row) => summarizeResources(row) || "—",
          },
          {
            key: "idle",
            header: t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_COL_IDLE_TIMEOUT),
            className: "w-[12%]",
            render: (row) => (row.idle_seconds ? `${row.idle_seconds}s` : "—"),
          },
          {
            key: "access",
            header: t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_COL_ACCESS),
            className: "w-[10%]",
            render: (row) =>
              row.is_private
                ? t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_PRIVATE)
                : t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_ACCESS_PUBLIC),
          },
          {
            key: "source",
            header: t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_COL_SOURCE),
            className: "w-[12%]",
            render: (row) =>
              row.source === "file"
                ? t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_SOURCE_FILE)
                : t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_SOURCE_DB),
          },
          {
            key: "actions",
            header: "",
            className: "w-12 min-w-12 text-right",
            render: (row) => (
              <SuperAdminRowMenu
                testId={`super-admin-sandbox-spec-actions-${row.name}`}
                ariaLabel={t(I18nKey.SUPER_ADMIN$ROW_ACTIONS)}
                items={[
                  {
                    label: t(I18nKey.BUTTON$EDIT),
                    testId: `super-admin-sandbox-spec-edit-${row.name}`,
                    onSelect: () => navigate(sandboxSpecPath(row.name)),
                  },
                  {
                    label: t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_PERMISSIONS),
                    testId: `super-admin-sandbox-spec-permissions-${row.name}`,
                    onSelect: () =>
                      navigate(sandboxSpecPermissionsPath(row.name)),
                  },
                  {
                    label: t(I18nKey.BUTTON$DELETE),
                    testId: `super-admin-sandbox-spec-delete-${row.name}`,
                    destructive: true,
                    isDisabled: row.source === "file",
                    title:
                      row.source === "file"
                        ? t(I18nKey.SUPER_ADMIN$SANDBOX_SPEC_DELETE_CONFIGMAP)
                        : undefined,
                    onSelect: () => setRuntimeToDelete(row),
                  },
                ]}
              />
            ),
          },
        ]}
      />
      {runtimeToDelete ? (
        <OrgModal
          testId="super-admin-sandbox-spec-delete-confirm"
          title={t(I18nKey.SUPER_ADMIN$DELETE_SANDBOX_SPEC_TITLE)}
          description={
            <Trans
              i18nKey={I18nKey.SUPER_ADMIN$DELETE_SANDBOX_SPEC_CONFIRM}
              values={{ name: runtimeToDelete.name }}
              components={{ name: <span className="text-white" /> }}
            />
          }
          primaryButtonText={t(I18nKey.BUTTON$CONFIRM)}
          secondaryButtonText={t(I18nKey.BUTTON$CANCEL)}
          primaryButtonTestId="super-admin-sandbox-spec-delete-confirm-submit"
          secondaryButtonTestId="super-admin-sandbox-spec-delete-confirm-cancel"
          onPrimaryClick={confirmDelete}
          onClose={() => setRuntimeToDelete(null)}
          isLoading={deleteRuntime.isPending}
        />
      ) : null}
    </div>
  );
}
