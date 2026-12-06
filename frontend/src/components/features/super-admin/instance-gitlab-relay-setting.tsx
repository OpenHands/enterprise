import { useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import type { GitLabRelayTargets } from "#/api/admin-service/admin.types";
import { SettingsSwitch } from "#/components/features/settings/settings-switch";
import { useSetGitLabRelayEnabled } from "#/hooks/mutation/use-super-admin-mutations";
import {
  useExcludeGitLabRelayOrg,
  useIncludeGitLabRelayOrg,
} from "#/hooks/mutation/use-set-gitlab-relay-targeting";
import {
  GITLAB_RELAY_TARGETS_QUERY_KEY,
  useGitLabRelayTargets,
} from "#/hooks/query/use-gitlab-relay-flag";
import { useSuperAdminTeamOrganizations } from "#/hooks/query/use-super-admin";
import { I18nKey } from "#/i18n/declaration";

export interface OrgOption {
  id: string;
  name: string;
}

export interface GitLabRelayOrgTargetsProps {
  organizations: OrgOption[];
  includedOrgIds: string[];
  pending: boolean;
  onInclude: (orgId: string) => void;
  onExclude: (orgId: string) => void;
}

/**
 * The organizations brokered GitLab is enabled for. Each action adds or
 * removes exactly one organization; nothing replaces the whole list.
 */
export function GitLabRelayOrgTargets({
  organizations,
  includedOrgIds,
  pending,
  onInclude,
  onExclude,
}: GitLabRelayOrgTargetsProps) {
  const { t } = useTranslation();
  const [selected, setSelected] = useState("");
  const included = useMemo(
    () => Array.from(new Set(includedOrgIds)),
    [includedOrgIds],
  );
  const offered = organizations.filter((org) => !included.includes(org.id));
  const nameFor = (id: string) =>
    organizations.find((org) => org.id === id)?.name ??
    t(I18nKey.SUPER_ADMIN$GITLAB_RELAY_UNKNOWN_ORG, { id });

  const include = () => {
    if (!offered.some((org) => org.id === selected)) {
      return;
    }
    onInclude(selected);
    setSelected("");
  };

  return (
    <div className="flex flex-col gap-2 text-sm">
      <div className="flex items-center gap-2">
        <label htmlFor="gitlab-relay-org-select">
          {t(I18nKey.SUPER_ADMIN$GITLAB_RELAY_ADD_ORG)}
        </label>
        <select
          id="gitlab-relay-org-select"
          data-testid="gitlab-relay-org-select"
          value={selected}
          disabled={pending || offered.length === 0}
          onChange={(event) => setSelected(event.target.value)}
        >
          <option value="">
            {t(I18nKey.SUPER_ADMIN$GITLAB_RELAY_SELECT_ORG)}
          </option>
          {offered.map((org) => (
            <option key={org.id} value={org.id}>
              {org.name}
            </option>
          ))}
        </select>
        <button
          type="button"
          onClick={include}
          disabled={pending || !selected}
          data-testid="gitlab-relay-add-org"
        >
          {t(I18nKey.SUPER_ADMIN$GITLAB_RELAY_ADD)}
        </button>
      </div>
      <ul aria-label={t(I18nKey.SUPER_ADMIN$GITLAB_RELAY_ORGS)}>
        {included.length === 0 ? (
          <li>{t(I18nKey.SUPER_ADMIN$GITLAB_RELAY_NO_ORGS)}</li>
        ) : null}
        {included.map((id) => (
          <li key={id} className="flex items-center gap-2">
            {nameFor(id)}
            <button
              type="button"
              onClick={() => onExclude(id)}
              disabled={pending}
              aria-label={t(I18nKey.SUPER_ADMIN$GITLAB_RELAY_REMOVE_ORG, {
                name: nameFor(id),
              })}
              data-testid={`gitlab-relay-remove-${id}`}
            >
              {t(I18nKey.SUPER_ADMIN$GITLAB_RELAY_REMOVE)}
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Super Admin > Instance: the GitLab HTTPS Relay beta switch and targets. */
export function InstanceGitLabRelaySetting() {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const targets = useGitLabRelayTargets();
  const orgs = useSuperAdminTeamOrganizations();
  const { mutate: setEnabled, isPending: isSettingEnabled } =
    useSetGitLabRelayEnabled();
  const include = useIncludeGitLabRelayOrg();
  const exclude = useExcludeGitLabRelayOrg();
  const organizations = useMemo<OrgOption[]>(
    () => (orgs.data ?? []).map((org) => ({ id: org.id, name: org.name })),
    [orgs.data],
  );

  return (
    <div
      className="flex flex-col gap-1"
      data-testid="super-admin-instance-gitlab-relay"
    >
      <SettingsSwitch
        testId="super-admin-instance-enable-gitlab-relay"
        isToggled={targets.data?.enabled === true}
        isDisabled={isSettingEnabled || !targets.data}
        onToggle={(enabled) =>
          setEnabled(enabled, {
            onSuccess: (flag) =>
              queryClient.setQueryData<GitLabRelayTargets>(
                GITLAB_RELAY_TARGETS_QUERY_KEY,
                (current) => current && { ...current, enabled: flag.enabled },
              ),
          })
        }
      >
        {t(I18nKey.SUPER_ADMIN$INSTANCE_ENABLE_GITLAB_RELAY)}
      </SettingsSwitch>
      <p className="text-xs text-[var(--oh-muted)]">
        {t(I18nKey.SUPER_ADMIN$INSTANCE_ENABLE_GITLAB_RELAY_HINT)}
      </p>
      {targets.isError ? (
        <p role="alert" className="text-xs">
          {t(I18nKey.SUPER_ADMIN$GITLAB_RELAY_LOAD_ERROR)}
        </p>
      ) : (
        <GitLabRelayOrgTargets
          organizations={organizations}
          includedOrgIds={targets.data?.org_ids ?? []}
          pending={
            !targets.data ||
            orgs.isLoading ||
            include.isPending ||
            exclude.isPending
          }
          onInclude={(orgId) => include.mutate(orgId)}
          onExclude={(orgId) => exclude.mutate(orgId)}
        />
      )}
    </div>
  );
}
