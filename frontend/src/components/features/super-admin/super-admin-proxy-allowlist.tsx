import { useState } from "react";
import { Trans, useTranslation } from "react-i18next";
import { Plus } from "lucide-react";
import { OrgModal } from "#/components/shared/modals/org-modal";
import { Pagination } from "#/ui/pagination";
import {
  useCreateProxyAllowlistEntry,
  useDeleteProxyAllowlistEntry,
  useUpdateProxyAllowlistEntry,
} from "#/hooks/mutation/use-proxy-allowlist-mutations";
import { useSuperAdminProxyAllowlist } from "#/hooks/query/use-super-admin-proxy-allowlist";
import { useClampPage } from "#/hooks/use-clamp-page";
import { useDebounce } from "#/hooks/use-debounce";
import type {
  ProxyAllowlistEntry,
  ProxyAllowlistEntryFields,
} from "#/api/proxy-allowlist-service/proxy-allowlist.types";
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
import { purposeLabel } from "./proxy-allowlist-purposes";
import { SuperAdminSearchField } from "./super-admin-search-field";
import { ProxyAllowlistEntryModal } from "./super-admin-proxy-allowlist-modal";

const PAGE_SIZE = 20;

const navCopy = () =>
  SUPER_ADMIN_NAV_ITEMS.find(
    (item) => item.to === SUPER_ADMIN_PATHS.proxyAllowlist,
  ) ?? SUPER_ADMIN_NAV_ITEMS[0];

const entryFields = (
  entry: ProxyAllowlistEntry,
): ProxyAllowlistEntryFields => ({
  purpose: entry.purpose,
  scheme: entry.scheme,
  host_pattern: entry.host_pattern,
  port: entry.port,
  path_prefix: entry.path_prefix,
  description: entry.description,
  enabled: entry.enabled,
});

export function SuperAdminProxyAllowlist() {
  const { t } = useTranslation();
  const copy = navCopy();
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(1);
  const debouncedQuery = useDebounce(query.trim(), 300);
  const { data, isLoading, isError } = useSuperAdminProxyAllowlist({
    page,
    limit: PAGE_SIZE,
    q: debouncedQuery || undefined,
  });
  const create = useCreateProxyAllowlistEntry();
  const update = useUpdateProxyAllowlistEntry();
  const remove = useDeleteProxyAllowlistEntry();
  const [adding, setAdding] = useState(false);
  const [toEdit, setToEdit] = useState<ProxyAllowlistEntry | null>(null);
  const [toDelete, setToDelete] = useState<ProxyAllowlistEntry | null>(null);

  const totalPages = data ? Math.ceil(data.total / PAGE_SIZE) : 0;
  useClampPage(page, totalPages, setPage);

  return (
    <div
      className="flex flex-col gap-4"
      data-testid="super-admin-proxy-allowlist"
    >
      <SuperAdminPageHeader
        title={t(copy.text)}
        subtitle={t(copy.subtitle)}
        action={
          <BrandButton
            type="button"
            variant="primary"
            testId="super-admin-add-proxy-allowlist-entry"
            startContent={<Plus className="h-4 w-4" />}
            onClick={() => setAdding(true)}
          >
            {t(I18nKey.SUPER_ADMIN$ADD_PROXY_ALLOWLIST_ENTRY)}
          </BrandButton>
        }
      />
      <p className="text-sm text-[var(--oh-muted)]">
        {t(I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_HINT)}
      </p>
      <SuperAdminSearchField
        testId="super-admin-proxy-allowlist-search"
        value={query}
        placeholder={t(I18nKey.SUPER_ADMIN$SEARCH_PROXY_ALLOWLIST)}
        onChange={(value) => {
          setQuery(value);
          setPage(1);
        }}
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
      <SuperAdminTable<ProxyAllowlistEntry>
        testId="super-admin-proxy-allowlist-table"
        rows={data?.items ?? []}
        getRowKey={(row) => String(row.id)}
        empty={t(I18nKey.SUPER_ADMIN$EMPTY_PROXY_ALLOWLIST)}
        columns={[
          {
            key: "purpose",
            header: t(I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_COL_PURPOSE),
            className: "w-[12%]",
            render: (row) => purposeLabel(t, row.purpose),
          },
          {
            key: "host",
            header: t(I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_COL_HOST),
            className: "w-[22%]",
            render: (row) => (
              <span className="block truncate" title={row.host_pattern}>
                {row.scheme === "http" ? "http://" : ""}
                {row.host_pattern}
              </span>
            ),
          },
          {
            key: "path",
            header: t(I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_COL_PATH),
            className: "w-[14%]",
            render: (row) => (
              <span className="block truncate" title={row.path_prefix}>
                {row.path_prefix}
              </span>
            ),
          },
          {
            key: "port",
            header: t(I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_COL_PORT),
            className: "w-[8%]",
            render: (row) => row.port,
          },
          {
            key: "description",
            header: t(I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_COL_DESCRIPTION),
            className: "w-[20%]",
            render: (row) => (
              <span className="block truncate" title={row.description ?? ""}>
                {row.description ?? "—"}
              </span>
            ),
          },
          {
            key: "status",
            header: t(I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_COL_STATUS),
            className: "w-[12%]",
            render: (row) =>
              row.enabled
                ? t(I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_STATUS_ENABLED)
                : t(I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_STATUS_DISABLED),
          },
          {
            key: "actions",
            header: "",
            className: "w-12 min-w-12 text-right",
            render: (row) => (
              <SuperAdminRowMenu
                testId={`super-admin-proxy-allowlist-actions-${row.id}`}
                ariaLabel={t(I18nKey.SUPER_ADMIN$ROW_ACTIONS)}
                items={[
                  {
                    label: t(I18nKey.BUTTON$EDIT),
                    testId: `super-admin-proxy-allowlist-edit-${row.id}`,
                    onSelect: () => setToEdit(row),
                  },
                  {
                    label: t(
                      row.enabled
                        ? I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_DISABLE
                        : I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_ENABLE,
                    ),
                    testId: `super-admin-proxy-allowlist-toggle-${row.id}`,
                    onSelect: () =>
                      update.mutate({
                        ...entryFields(row),
                        id: row.id,
                        enabled: !row.enabled,
                      }),
                  },
                  {
                    label: t(I18nKey.BUTTON$DELETE),
                    testId: `super-admin-proxy-allowlist-delete-${row.id}`,
                    destructive: true,
                    onSelect: () => setToDelete(row),
                  },
                ]}
              />
            ),
          },
        ]}
      />
      {totalPages > 1 ? (
        <Pagination
          currentPage={page}
          totalPages={totalPages}
          onPageChange={setPage}
        />
      ) : null}
      {adding ? (
        <ProxyAllowlistEntryModal
          isLoading={create.isPending}
          onSubmit={(fields) =>
            create.mutate(fields, { onSuccess: () => setAdding(false) })
          }
          onClose={() => setAdding(false)}
        />
      ) : null}
      {toEdit ? (
        <ProxyAllowlistEntryModal
          entry={toEdit}
          isLoading={update.isPending}
          onSubmit={(fields) =>
            update.mutate(
              { ...fields, id: toEdit.id },
              { onSuccess: () => setToEdit(null) },
            )
          }
          onClose={() => setToEdit(null)}
        />
      ) : null}
      {toDelete ? (
        <OrgModal
          testId="super-admin-proxy-allowlist-delete-confirm"
          title={t(I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_DELETE_TITLE)}
          description={
            <Trans
              i18nKey={I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_DELETE_CONFIRM}
              values={{
                name: `${toDelete.host_pattern}${toDelete.path_prefix}`,
              }}
              components={{ name: <span className="text-white" /> }}
            />
          }
          primaryButtonText={t(I18nKey.BUTTON$CONFIRM)}
          secondaryButtonText={t(I18nKey.BUTTON$CANCEL)}
          primaryButtonTestId="super-admin-proxy-allowlist-delete-confirm-submit"
          secondaryButtonTestId="super-admin-proxy-allowlist-delete-confirm-cancel"
          onPrimaryClick={() =>
            remove.mutate(
              { id: toDelete.id },
              { onSuccess: () => setToDelete(null) },
            )
          }
          onClose={() => setToDelete(null)}
          isLoading={remove.isPending}
        />
      ) : null}
    </div>
  );
}
