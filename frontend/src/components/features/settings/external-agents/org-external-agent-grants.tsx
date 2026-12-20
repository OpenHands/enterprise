import React from "react";
import ReactDOM from "react-dom";
import { Search } from "lucide-react";
import { useTranslation } from "react-i18next";
import type {
  ExternalAgentClientId,
  ExternalAgentGrant,
} from "#/api/organization-service/external-agents.api";
import { BrandButton } from "#/components/features/settings/brand-button";
import { OrgModal } from "#/components/shared/modals/org-modal";
import {
  useRevokeAllExternalAgentGrants,
  useRevokeExternalAgentGrant,
} from "#/hooks/mutation/use-external-agents-mutations";
import { useExternalAgentGrants } from "#/hooks/query/use-external-agents";
import { useDebounce } from "#/hooks/use-debounce";
import { I18nKey } from "#/i18n/declaration";
import { Pagination } from "#/ui/pagination";
import { Typography } from "#/ui/typography";
import {
  formControlInlineInputClassName,
  formControlNativeSelectClassName,
  formControlShellClassName,
} from "#/utils/form-control-classes";
import { cn } from "#/utils/utils";
import { EXTERNAL_AGENT_CLIENTS } from "./external-agent-clients";
import { ExternalAgentGrantsTable } from "./external-agent-grants-table";

const PAGE_SIZE = 25;

/** Org admin view of every connected agent: searchable by email, filterable by agent, paged. */
export function OrgExternalAgentGrants() {
  const { t } = useTranslation();
  const [page, setPage] = React.useState(1);
  const [emailFilter, setEmailFilter] = React.useState("");
  const [client, setClient] = React.useState<ExternalAgentClientId | "">("");
  const [confirmingRevokeAll, setConfirmingRevokeAll] = React.useState(false);
  const debouncedEmail = useDebounce(emailFilter, 300);

  React.useEffect(() => {
    setPage(1);
  }, [debouncedEmail, client]);

  const { data, isFetching } = useExternalAgentGrants({
    scope: "org",
    page,
    limit: PAGE_SIZE,
    email: debouncedEmail || undefined,
    client: client || undefined,
  });
  const { data: everything } = useExternalAgentGrants({
    scope: "org",
    limit: 1,
  });
  const revokeGrant = useRevokeExternalAgentGrant();
  const revokeAll = useRevokeAllExternalAgentGrants();

  const grants: ExternalAgentGrant[] = data?.items ?? [];
  const total = data?.total ?? 0;
  const totalPages = Math.ceil(total / PAGE_SIZE);
  const orgTotal = everything?.total ?? 0;
  const isFiltering = debouncedEmail !== "" || client !== "";

  return (
    <section className="flex flex-col gap-3" data-testid="org-external-agents">
      <div className="flex items-center justify-between gap-4">
        <div className="flex items-baseline gap-2">
          <Typography.H3>{t(I18nKey.EXTERNAL_AGENTS$CONNECTED)}</Typography.H3>
          <span
            data-testid="external-agents-count"
            className="text-xs text-[var(--oh-muted)]"
          >
            {t(I18nKey.EXTERNAL_AGENTS$COUNT, { count: total })}
          </span>
        </div>
        <BrandButton
          testId="external-agents-revoke-all"
          type="button"
          variant="ghost-danger"
          isDisabled={orgTotal === 0 || revokeAll.isPending}
          onClick={() => setConfirmingRevokeAll(true)}
        >
          {t(I18nKey.EXTERNAL_AGENTS$REVOKE_ALL)}
        </BrandButton>
      </div>

      <div className="flex items-center gap-3">
        <div className={cn(formControlShellClassName, "flex-1")}>
          <Search
            size={16}
            className="ml-3 shrink-0 text-tertiary-alt"
            aria-hidden
          />
          <input
            data-testid="external-agents-email-filter"
            type="text"
            value={emailFilter}
            placeholder={t(I18nKey.ORG$SEARCH_BY_EMAIL)}
            onChange={(event) => setEmailFilter(event.target.value)}
            className={cn(formControlInlineInputClassName, "text-white")}
          />
        </div>
        <select
          data-testid="external-agents-client-filter"
          aria-label={t(I18nKey.EXTERNAL_AGENTS$COL_AGENT)}
          value={client}
          onChange={(event) =>
            setClient(event.target.value as ExternalAgentClientId | "")
          }
          className={cn(formControlNativeSelectClassName, "w-44")}
        >
          <option value="">{t(I18nKey.EXTERNAL_AGENTS$ALL_AGENTS)}</option>
          {EXTERNAL_AGENT_CLIENTS.map((option) => (
            <option key={option.id} value={option.id}>
              {option.name}
            </option>
          ))}
        </select>
      </div>

      {grants.length === 0 ? (
        <p className="text-sm text-muted" data-testid="external-agents-empty">
          {t(
            isFiltering
              ? I18nKey.EXTERNAL_AGENTS$NO_MATCHES
              : I18nKey.EXTERNAL_AGENTS$NONE_CONNECTED,
          )}
        </p>
      ) : (
        <ExternalAgentGrantsTable
          testId="external-agents-grants"
          grants={grants}
          showUser
          isRevoking={revokeGrant.isPending || isFetching}
          onRevoke={(grant) => revokeGrant.mutate(grant.id)}
        />
      )}

      {totalPages > 1 && (
        <Pagination
          currentPage={page}
          totalPages={totalPages}
          onPageChange={setPage}
          className="py-2"
        />
      )}

      {confirmingRevokeAll &&
        ReactDOM.createPortal(
          <OrgModal
            title={t(I18nKey.EXTERNAL_AGENTS$REVOKE_ALL_TITLE)}
            description={t(I18nKey.EXTERNAL_AGENTS$REVOKE_ALL_WARNING, {
              count: orgTotal,
            })}
            primaryButtonText={t(I18nKey.EXTERNAL_AGENTS$REVOKE_ALL)}
            secondaryButtonText={t(I18nKey.BUTTON$CANCEL)}
            primaryButtonTestId="external-agents-revoke-all-confirm"
            onPrimaryClick={() =>
              revokeAll.mutate(undefined, {
                onSettled: () => setConfirmingRevokeAll(false),
              })
            }
            onClose={() => setConfirmingRevokeAll(false)}
            isLoading={revokeAll.isPending}
          />,
          document.getElementById("portal-root") || document.body,
        )}
    </section>
  );
}
