import { type ReactNode, useMemo, useState } from "react";
import { Trans, useTranslation } from "react-i18next";
import { useNavigate } from "react-router";
import { Plus } from "lucide-react";
import { CreateOrganizationModal } from "#/components/features/org/create-organization-modal";
import { CreatePasswordResetLinkModal } from "#/components/features/org/create-password-reset-link-modal";
import { InviteOrganizationMemberModal } from "#/components/features/org/invite-organization-member-modal";
import { MintSignupLinkModal } from "#/components/features/org/mint-signup-link-modal";
import { SettingsSwitch } from "#/components/features/settings/settings-switch";
import { OrgModal } from "#/components/shared/modals/org-modal";
import { useConfig } from "#/hooks/query/use-config";
import { useMe } from "#/hooks/query/use-me";
import {
  useDeleteSuperAdminOrganization,
  useGrantSuperAdmin,
  useResetSuperAdminSandboxAccess,
  useRevokeSuperAdmin,
  useSetAgentProfilesEnabled,
  useSetAuditLogEnabled,
  useSetCanvasAppsEnabled,
  useSetExternalMcpEnabled,
  useSetFactoriesEnabled,
  useSetFactoryDashboardsEnabled,
  useSetGithubRepoSearchScopedToInstallations,
  useSetOrgMcpServersEnabled,
  useSetOrgSandboxSpecsEnabled,
  useSetSecretProxyEnabled,
  useSetServiceAccountsEnabled,
  useUpdateSetupState,
} from "#/hooks/mutation/use-super-admin-mutations";
import {
  useSetupState,
  useSuperAdminOrganizations,
  useSuperAdmins,
  useSuperAdminTeamOrganizations,
  useSuperAdminUsers,
} from "#/hooks/query/use-super-admin";
import { useClampPage } from "#/hooks/use-clamp-page";
import { useDebounce } from "#/hooks/use-debounce";
import { Pagination } from "#/ui/pagination";
import { I18nKey } from "#/i18n/declaration";
import { cn } from "#/utils/utils";
import {
  SUPER_ADMIN_NAV_ITEMS,
  SUPER_ADMIN_PATHS,
} from "#/constants/super-admin-nav";
import {
  BrandButton,
  SuperAdminPageHeader,
  SuperAdminRowMenu,
  SuperAdminSearchField,
  SuperAdminStatusLabel,
  SuperAdminTable,
  SuperAdminUserMemberships,
  USER_TABLE_CELL_CLASS_NAME,
} from "./super-admin-chrome";
import { DirectoryUuid } from "./directory-uuid";
import { OperationalSettingsForm } from "./operational-settings-form";
import { SuperAdminDashboard } from "./super-admin-dashboard";
import { InstanceLogoSetting } from "./instance-logo-setting";
import { InstanceCompanyNameSetting } from "./instance-company-name-setting";
import { InstanceOfflineLicense } from "./instance-offline-license";
import { InstanceGitLabRelaySetting } from "./instance-gitlab-relay-setting";
import { InstanceAuditLogRetentionSetting } from "./instance-audit-log-retention-setting";
import { SuperAdminUserGroupsModal } from "./super-admin-user-groups-modal";
import { SuperAdminSetupGuide } from "./super-admin-setup-guide";
import { CreatePasswordUserModal } from "./create-password-user-modal";
import type {
  SuperAdminAdminRow,
  SuperAdminMembership,
  SuperAdminOrgRole,
  SuperAdminOrgRow,
  SuperAdminUserRow,
} from "./super-admin-types";
import { SuperAdminGrantSelfAccessModal } from "./super-admin-grant-self-access-modal";
import { useSuperAdminViewOrg } from "./use-super-admin-view-org";
import { CustomerCenterLink } from "#/components/features/license/customer-center-link";
import { LicenseLimitNotice } from "#/components/features/license/license-limit-notice";
import { LicenseSettings } from "#/components/features/license/license-settings";
import { useLicenseLimitGuard } from "#/hooks/use-license-limit";

const PAGE_SIZE = 20;

function navCopy(path: string) {
  return (
    SUPER_ADMIN_NAV_ITEMS.find((item) => item.to === path) ??
    SUPER_ADMIN_NAV_ITEMS[0]
  );
}

function toOrgRole(role: string): SuperAdminOrgRole {
  if (role === "owner" || role === "admin") {
    return role;
  }
  return "member";
}

function deriveUserStatus(
  memberships: { status: string | null }[],
): SuperAdminUserRow["status"] {
  if (memberships.length === 0) {
    return "active";
  }
  if (memberships.some((m) => m.status === "invited")) {
    return "invited";
  }
  return "active";
}

export function SuperAdminOverview() {
  return <SuperAdminDashboard />;
}

export function SuperAdminSetup() {
  return <SuperAdminSetupGuide />;
}

export function SuperAdminOrganizations() {
  const { t } = useTranslation();
  const { data: me } = useMe();
  const { data: config } = useConfig();
  // Invitations are sent by email, so without SMTP or Resend on the instance
  // (``email_enabled``) there is nothing to send and the item is not offered.
  const emailEnabled = Boolean(config?.email_enabled);
  // Org-only installs hide personal workspaces (see useOrganizations), so the
  // table lists team organizations only.
  const hidePersonalWorkspaces =
    config?.feature_flags?.hide_personal_workspaces === true;
  const {
    viewOrg,
    canViewOrg,
    pendingOrg,
    dismissGrant,
    confirmGrant,
    userId,
  } = useSuperAdminViewOrg();
  const copy = navCopy(SUPER_ADMIN_PATHS.organizations);
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(1);
  const debouncedQuery = useDebounce(query.trim(), 300);
  const [createOpen, setCreateOpen] = useState(false);
  const [inviteOrgId, setInviteOrgId] = useState<string | null>(null);
  const guardUserLimit = useLicenseLimitGuard("users");
  const guardOrgLimit = useLicenseLimitGuard("orgs");
  const [orgToRemove, setOrgToRemove] = useState<SuperAdminOrgRow | null>(null);
  const { data, isLoading, isError } = useSuperAdminOrganizations({
    page,
    limit: PAGE_SIZE,
    q: debouncedQuery || undefined,
    includePersonal: !hidePersonalWorkspaces,
  });
  const [orgToReset, setOrgToReset] = useState<SuperAdminOrgRow | null>(null);
  const { data: teamOrgs } = useSuperAdminTeamOrganizations(
    inviteOrgId !== null,
  );
  const deleteOrg = useDeleteSuperAdminOrganization();
  const resetSandboxAccess = useResetSuperAdminSandboxAccess();

  const rows: SuperAdminOrgRow[] = useMemo(
    () =>
      (data?.items ?? []).map((org) => ({
        id: org.id,
        // A personal workspace is stored as user_<id>_org; show the name the
        // rest of the app uses.
        name: org.is_personal ? t(I18nKey.ORG$PERSONAL_WORKSPACE) : org.name,
        members: org.member_count,
        status: org.status === "suspended" ? "suspended" : "active",
        contactEmail: org.contact_email ?? "",
        isPersonal: org.is_personal,
        hasSandboxAccessPolicy: org.has_sandbox_access_policy,
      })),
    [data, t],
  );
  const totalPages = data ? Math.ceil(data.total / PAGE_SIZE) : 0;
  useClampPage(page, totalPages, setPage);

  const confirmRemoveOrg = () => {
    if (!orgToRemove) {
      return;
    }
    deleteOrg.mutate(
      { orgId: orgToRemove.id },
      { onSuccess: () => setOrgToRemove(null) },
    );
  };

  return (
    <div
      className="flex flex-col gap-4"
      data-testid="super-admin-organizations"
    >
      <SuperAdminPageHeader
        title={t(copy.text)}
        subtitle={t(copy.subtitle)}
        action={
          <BrandButton
            type="button"
            variant="primary"
            testId="super-admin-create-org"
            startContent={<Plus className="h-4 w-4" />}
            onClick={guardOrgLimit(() => setCreateOpen(true))}
          >
            {t(I18nKey.ORG$CREATE_ORGANIZATION)}
          </BrandButton>
        }
      />
      <LicenseLimitNotice kind="orgs" />
      <SuperAdminSearchField
        testId="super-admin-org-search"
        value={query}
        placeholder={t(I18nKey.SUPER_ADMIN$SEARCH_ORGS)}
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
      <SuperAdminTable<SuperAdminOrgRow>
        testId="super-admin-orgs-table"
        rows={rows}
        getRowKey={(row) => row.id}
        empty={t(I18nKey.SUPER_ADMIN$EMPTY_ORGS)}
        columns={[
          {
            key: "name",
            header: t(I18nKey.ORG$ORGANIZATION_NAME),
            className: "w-[28%]",
            render: (row) => (
              <div className="min-w-0">
                {canViewOrg(row.id, row.isPersonal === true) ? (
                  <button
                    type="button"
                    data-testid={`super-admin-org-open-${row.id}`}
                    className="block max-w-full truncate text-left hover:underline"
                    onClick={() => viewOrg(row.id, row.name)}
                  >
                    {row.name}
                  </button>
                ) : (
                  <span className="block truncate">{row.name}</span>
                )}
                <DirectoryUuid uuid={row.id} />
              </div>
            ),
          },
          {
            key: "members",
            header: t(I18nKey.SUPER_ADMIN$COL_MEMBERS),
            className: "w-[12%]",
            render: (row) => row.members,
          },
          {
            key: "email",
            header: t(I18nKey.ORG$CONTACT_EMAIL),
            className: "w-[36%]",
            render: (row) => (
              <span className="block truncate text-[var(--oh-muted)]">
                {row.contactEmail || "—"}
              </span>
            ),
          },
          {
            key: "status",
            header: t(I18nKey.SUPER_ADMIN$COL_STATUS),
            className: "w-[14%]",
            render: (row) => <SuperAdminStatusLabel status={row.status} />,
          },
          {
            key: "actions",
            header: "",
            className: "w-12 min-w-12 text-right",
            render: (row) =>
              canViewOrg(row.id, row.isPersonal === true) ? (
                <SuperAdminRowMenu
                  testId={`super-admin-org-actions-${row.id}`}
                  ariaLabel={t(I18nKey.SUPER_ADMIN$ROW_ACTIONS)}
                  items={[
                    {
                      label: t(I18nKey.SUPER_ADMIN$VIEW_ORG),
                      testId: `super-admin-org-view-${row.id}`,
                      onSelect: () => viewOrg(row.id, row.name),
                    },
                    // Personal workspaces belong to their user; the dashboard
                    // does not delete them.
                    ...(row.isPersonal
                      ? []
                      : [
                          ...(row.hasSandboxAccessPolicy
                            ? [
                                {
                                  label: t(
                                    I18nKey.SUPER_ADMIN$RESET_SANDBOX_ACCESS,
                                  ),
                                  testId: `super-admin-org-reset-sandbox-access-${row.id}`,
                                  onSelect: () => setOrgToReset(row),
                                },
                              ]
                            : []),
                          ...(emailEnabled
                            ? [
                                {
                                  label: t(I18nKey.SUPER_ADMIN$INVITE_BY_EMAIL),
                                  testId: `super-admin-org-invite-${row.id}`,
                                  onSelect: guardUserLimit(() =>
                                    setInviteOrgId(row.id),
                                  ),
                                },
                              ]
                            : []),
                          {
                            label: t(I18nKey.SUPER_ADMIN$REMOVE),
                            testId: `super-admin-org-remove-${row.id}`,
                            destructive: true,
                            onSelect: () => setOrgToRemove(row),
                          },
                        ]),
                  ]}
                />
              ) : null,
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
      {createOpen && (
        <CreateOrganizationModal
          contactEmail={me?.email}
          onClose={() => setCreateOpen(false)}
        />
      )}
      {inviteOrgId ? (
        <InviteOrganizationMemberModal
          organizations={(teamOrgs ?? []).map((org) => ({
            id: org.id,
            name: org.name,
          }))}
          defaultOrgId={inviteOrgId}
          onClose={() => setInviteOrgId(null)}
        />
      ) : null}
      {orgToReset ? (
        <OrgModal
          testId="super-admin-org-reset-sandbox-access-confirm"
          title={t(I18nKey.SUPER_ADMIN$RESET_SANDBOX_ACCESS)}
          description={t(I18nKey.SUPER_ADMIN$RESET_SANDBOX_ACCESS_DESCRIPTION, {
            name: orgToReset.name,
          })}
          primaryButtonText={t(I18nKey.BUTTON$CONFIRM)}
          secondaryButtonText={t(I18nKey.BUTTON$CANCEL)}
          primaryButtonTestId="super-admin-org-reset-sandbox-access-submit"
          secondaryButtonTestId="super-admin-org-reset-sandbox-access-cancel"
          onPrimaryClick={() =>
            resetSandboxAccess.mutate(orgToReset.id, {
              onSuccess: () => setOrgToReset(null),
            })
          }
          onClose={() => setOrgToReset(null)}
          isLoading={resetSandboxAccess.isPending}
        />
      ) : null}
      {orgToRemove ? (
        <OrgModal
          testId="super-admin-org-confirm"
          title={t(I18nKey.ORG$DELETE_ORGANIZATION)}
          description={
            <Trans
              i18nKey={I18nKey.ORG$DELETE_ORGANIZATION_WARNING_WITH_NAME}
              values={{ name: orgToRemove.name }}
              components={{ name: <span className="text-white" /> }}
            />
          }
          primaryButtonText={t(I18nKey.BUTTON$CONFIRM)}
          secondaryButtonText={t(I18nKey.BUTTON$CANCEL)}
          primaryButtonTestId="super-admin-org-confirm-submit"
          secondaryButtonTestId="super-admin-org-confirm-cancel"
          onPrimaryClick={confirmRemoveOrg}
          onClose={() => setOrgToRemove(null)}
          isLoading={deleteOrg.isPending}
        />
      ) : null}
      {pendingOrg ? (
        <SuperAdminGrantSelfAccessModal
          orgId={pendingOrg.orgId}
          orgName={pendingOrg.orgName}
          userId={userId}
          onClose={dismissGrant}
          onGranted={confirmGrant}
        />
      ) : null}
    </div>
  );
}

export function SuperAdminUsers() {
  const { t } = useTranslation();
  const { data: config } = useConfig();
  // The only account-creation path here is a sign-up link for the local
  // password IDP (see ``MintSignupLinkModal``); without an integrated IDP the
  // link could never be used, so it is hidden. The same flag gates the
  // per-row "Reset Password" action. Unlike the org-members view
  // (``ManageOrganizationMembers``) no extra permission check is needed: the
  // page itself is gated on instance Super Admin.
  const enableIntegratedIdp = !!config?.feature_flags?.enable_integrated_idp;
  const {
    viewOrg,
    canViewOrg,
    pendingOrg,
    dismissGrant,
    confirmGrant,
    userId,
  } = useSuperAdminViewOrg();
  const copy = navCopy(SUPER_ADMIN_PATHS.users);
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(1);
  const debouncedQuery = useDebounce(query.trim(), 300);
  const [mintLinkOpen, setMintLinkOpen] = useState(false);
  const [passwordUserOpen, setPasswordUserOpen] = useState(false);
  const guardUserLimit = useLicenseLimitGuard("users");
  const [managedUserId, setManagedUserId] = useState<string | null>(null);
  const [userForPasswordReset, setUserForPasswordReset] =
    useState<SuperAdminUserRow | null>(null);
  const [userToGrant, setUserToGrant] = useState<SuperAdminUserRow | null>(
    null,
  );
  const { data, isLoading, isError } = useSuperAdminUsers({
    page,
    limit: PAGE_SIZE,
    q: debouncedQuery || undefined,
  });
  const { data: teamOrgs } = useSuperAdminTeamOrganizations(
    mintLinkOpen || managedUserId !== null,
  );
  const grant = useGrantSuperAdmin();

  const users: SuperAdminUserRow[] = useMemo(
    () =>
      (data?.items ?? []).map((user) => {
        // A pending invitation has no account yet, so its email keys the row.
        const id = user.user_id ?? user.email ?? "";
        const memberships: SuperAdminMembership[] = user.memberships.map(
          (membership) => ({
            orgId: membership.org_id,
            // A personal workspace shares its owner's id and is stored as
            // user_<id>_org; show the name the rest of the app uses.
            orgName:
              membership.org_id === user.user_id
                ? t(I18nKey.ORG$PERSONAL_WORKSPACE)
                : membership.org_name,
            role: toOrgRole(membership.role),
            status: membership.status,
          }),
        );
        return {
          id,
          name: user.name || user.email || id,
          email: user.email ?? "",
          memberships,
          status:
            user.status === "inactive"
              ? "inactive"
              : deriveUserStatus(user.memberships),
          isPendingInvite: user.user_id === null,
          isSuperAdmin: user.is_super_admin,
        };
      }),
    [data, t],
  );
  const rows = users;
  const totalPages = data ? Math.ceil(data.total / PAGE_SIZE) : 0;
  useClampPage(page, totalPages, setPage);
  const teamOrgOptions = useMemo(
    () => (teamOrgs ?? []).map((org) => ({ id: org.id, name: org.name })),
    [teamOrgs],
  );

  const managedUser = users.find((user) => user.id === managedUserId) ?? null;

  return (
    <div className="flex flex-col gap-4" data-testid="super-admin-users">
      <SuperAdminPageHeader
        title={t(copy.text)}
        subtitle={t(copy.subtitle)}
        action={
          enableIntegratedIdp ? (
            <div className="flex flex-wrap gap-2">
              <BrandButton
                type="button"
                variant="secondary"
                testId="super-admin-create-password-user"
                onClick={guardUserLimit(() => setPasswordUserOpen(true))}
              >
                {t(I18nKey.SUPER_ADMIN$PASSWORD_USER_CREATE)}
              </BrandButton>
              <BrandButton
                type="button"
                variant="primary"
                testId="super-admin-create-signup-link"
                startContent={<Plus className="h-4 w-4" />}
                onClick={guardUserLimit(() => setMintLinkOpen(true))}
              >
                {t(I18nKey.ORG$CREATE_SIGNUP_LINK)}
              </BrandButton>
            </div>
          ) : undefined
        }
      />
      <LicenseLimitNotice kind="users" />
      <SuperAdminSearchField
        testId="super-admin-user-search"
        value={query}
        placeholder={t(I18nKey.SUPER_ADMIN$SEARCH_USERS)}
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
      <SuperAdminTable<SuperAdminUserRow>
        testId="super-admin-users-table"
        rows={rows}
        getRowKey={(row) => row.id}
        empty={t(I18nKey.SUPER_ADMIN$EMPTY_USERS)}
        onRowClick={(row) => setManagedUserId(row.id)}
        isRowClickable={(row) => !row.isPendingInvite}
        columns={[
          {
            key: "name",
            header: t(I18nKey.SUPER_ADMIN$COL_NAME),
            className: cn("w-[20%]", USER_TABLE_CELL_CLASS_NAME),
            render: (row) => (
              <div className="min-w-0">
                <span className="block truncate">{row.name}</span>
                {!row.isPendingInvite && <DirectoryUuid uuid={row.id} />}
              </div>
            ),
          },
          {
            key: "email",
            header: t(I18nKey.ORG$CONTACT_EMAIL),
            className: cn("w-[28%]", USER_TABLE_CELL_CLASS_NAME),
            render: (row) => (
              <span className="block truncate text-[var(--oh-muted)]">
                {row.email}
              </span>
            ),
          },
          {
            key: "org",
            header: t(I18nKey.SUPER_ADMIN$COL_ORG),
            className: cn("w-[24%]", USER_TABLE_CELL_CLASS_NAME),
            render: (row) => (
              <SuperAdminUserMemberships
                memberships={row.memberships}
                field="orgName"
                onOrgClick={viewOrg}
                canOpenOrg={(orgId) => canViewOrg(orgId, orgId === row.id)}
              />
            ),
          },
          {
            key: "role",
            header: t(I18nKey.SUPER_ADMIN$COL_ROLE),
            className: cn("w-[14%]", USER_TABLE_CELL_CLASS_NAME),
            render: (row) => (
              <SuperAdminUserMemberships
                memberships={row.memberships}
                field="role"
              />
            ),
          },
          {
            key: "status",
            header: t(I18nKey.SUPER_ADMIN$COL_STATUS),
            className: cn("w-[12%]", USER_TABLE_CELL_CLASS_NAME),
            render: (row) => <SuperAdminStatusLabel status={row.status} />,
          },
          {
            key: "actions",
            header: "",
            className: cn(
              "w-12 min-w-12 text-right",
              USER_TABLE_CELL_CLASS_NAME,
            ),
            // A pending invitation has no account to manage yet.
            render: (row) =>
              row.isPendingInvite ? null : (
                <SuperAdminRowMenu
                  testId={`super-admin-user-actions-${row.id}`}
                  ariaLabel={t(I18nKey.SUPER_ADMIN$ROW_ACTIONS)}
                  items={[
                    {
                      label: t(I18nKey.SUPER_ADMIN$MANAGE_USER),
                      testId: `super-admin-manage-user-${row.id}`,
                      onSelect: () => setManagedUserId(row.id),
                    },
                    {
                      label: t(I18nKey.SUPER_ADMIN$GRANT_ADMIN),
                      testId: `super-admin-user-grant-admin-${row.id}`,
                      // Already a Super Admin -- grant it again would be a
                      // no-op, so disable rather than letting it silently
                      // succeed and confuse whoever clicked it.
                      isDisabled: row.isSuperAdmin,
                      title: row.isSuperAdmin
                        ? t(I18nKey.SUPER_ADMIN$ALREADY_SUPER_ADMIN)
                        : undefined,
                      onSelect: () => setUserToGrant(row),
                    },
                    ...(enableIntegratedIdp
                      ? [
                          {
                            label: t(I18nKey.ORG$CREATE_PASSWORD_RESET_LINK),
                            testId: `super-admin-reset-password-${row.id}`,
                            onSelect: () => setUserForPasswordReset(row),
                          },
                        ]
                      : []),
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
      {mintLinkOpen && (
        <MintSignupLinkModal
          orgId={null}
          organizations={teamOrgOptions}
          onClose={() => setMintLinkOpen(false)}
        />
      )}
      {passwordUserOpen ? (
        <CreatePasswordUserModal onClose={() => setPasswordUserOpen(false)} />
      ) : null}
      {managedUser ? (
        <SuperAdminUserGroupsModal
          user={managedUser}
          organizations={teamOrgOptions}
          isSelf={managedUser.id === userId}
          onClose={() => setManagedUserId(null)}
        />
      ) : null}
      {userToGrant ? (
        <OrgModal
          testId="super-admin-user-grant-admin-confirm"
          title={t(I18nKey.SUPER_ADMIN$GRANT_ADMIN)}
          description={
            <Trans
              i18nKey={I18nKey.SUPER_ADMIN$GRANT_ADMIN_CONFIRM}
              values={{ name: userToGrant.email || userToGrant.name }}
              components={{ name: <span className="text-white" /> }}
            />
          }
          primaryButtonText={t(I18nKey.BUTTON$CONFIRM)}
          secondaryButtonText={t(I18nKey.BUTTON$CANCEL)}
          primaryButtonTestId="super-admin-user-grant-admin-confirm-submit"
          secondaryButtonTestId="super-admin-user-grant-admin-confirm-cancel"
          onPrimaryClick={() =>
            grant.mutate(
              { userId: userToGrant.id },
              { onSuccess: () => setUserToGrant(null) },
            )
          }
          onClose={() => setUserToGrant(null)}
          isLoading={grant.isPending}
        />
      ) : null}
      {pendingOrg ? (
        <SuperAdminGrantSelfAccessModal
          orgId={pendingOrg.orgId}
          orgName={pendingOrg.orgName}
          userId={userId}
          onClose={dismissGrant}
          onGranted={confirmGrant}
        />
      ) : null}
      {userForPasswordReset ? (
        <CreatePasswordResetLinkModal
          email={userForPasswordReset.email}
          onClose={() => setUserForPasswordReset(null)}
        />
      ) : null}
    </div>
  );
}

export function SuperAdminAdmins() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { userId } = useSuperAdminViewOrg();
  const copy = navCopy(SUPER_ADMIN_PATHS.admins);
  const [adminToRevoke, setAdminToRevoke] = useState<SuperAdminAdminRow | null>(
    null,
  );
  const [page, setPage] = useState(1);
  const { data, isLoading, isError } = useSuperAdmins({
    page,
    limit: PAGE_SIZE,
  });
  const revoke = useRevokeSuperAdmin();

  const admins: SuperAdminAdminRow[] = useMemo(
    () =>
      (data?.items ?? []).map((admin) => ({
        id: admin.user_id,
        name: admin.email?.split("@")[0] || admin.user_id,
        email: admin.email ?? "",
      })),
    [data],
  );
  const totalPages = data ? Math.ceil(data.total / PAGE_SIZE) : 0;
  useClampPage(page, totalPages, setPage);

  return (
    <div className="flex flex-col gap-4" data-testid="super-admin-admins">
      <SuperAdminPageHeader
        title={t(copy.text)}
        subtitle={t(copy.subtitle)}
        action={
          <BrandButton
            type="button"
            variant="secondary"
            testId="super-admin-admins-go-to-users"
            onClick={() => navigate(SUPER_ADMIN_PATHS.users)}
          >
            {t(I18nKey.SUPER_ADMIN$ADMINS_GO_TO_USERS)}
          </BrandButton>
        }
      />
      <p className="text-sm text-[var(--oh-muted)]">
        {t(I18nKey.SUPER_ADMIN$ADMINS_HINT)}
      </p>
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
      <SuperAdminTable<SuperAdminAdminRow>
        testId="super-admin-admins-table"
        rows={admins}
        getRowKey={(row) => row.id}
        empty={t(I18nKey.SUPER_ADMIN$EMPTY_ADMINS)}
        columns={[
          {
            key: "name",
            header: t(I18nKey.SUPER_ADMIN$COL_NAME),
            render: (row) => row.name,
          },
          {
            key: "email",
            header: t(I18nKey.ORG$CONTACT_EMAIL),
            render: (row) => row.email,
          },
          {
            key: "actions",
            header: "",
            className: "w-12 min-w-12 text-right",
            render: (row) => {
              const isSelf = row.id === userId;
              return (
                <SuperAdminRowMenu
                  testId={`super-admin-admin-actions-${row.id}`}
                  ariaLabel={t(I18nKey.SUPER_ADMIN$ROW_ACTIONS)}
                  items={[
                    {
                      label: t(I18nKey.SUPER_ADMIN$REVOKE),
                      testId: `super-admin-admin-revoke-${row.id}`,
                      destructive: true,
                      // Nobody may revoke their own Super Admin access --
                      // not even when other Super Admins exist -- so they
                      // can never accidentally lock themselves out.
                      isDisabled: isSelf,
                      title: isSelf
                        ? t(I18nKey.SUPER_ADMIN$CANNOT_REVOKE_SELF)
                        : undefined,
                      onSelect: () => setAdminToRevoke(row),
                    },
                  ]}
                />
              );
            },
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
      {adminToRevoke ? (
        <OrgModal
          testId="super-admin-revoke-confirm"
          title={t(I18nKey.SUPER_ADMIN$REVOKE_ADMIN_TITLE)}
          description={
            <Trans
              i18nKey={I18nKey.SUPER_ADMIN$REVOKE_ADMIN_CONFIRM}
              values={{ name: adminToRevoke.email || adminToRevoke.name }}
              components={{ name: <span className="text-white" /> }}
            />
          }
          primaryButtonText={t(I18nKey.BUTTON$CONFIRM)}
          secondaryButtonText={t(I18nKey.BUTTON$CANCEL)}
          primaryButtonTestId="super-admin-revoke-confirm-submit"
          secondaryButtonTestId="super-admin-revoke-confirm-cancel"
          onPrimaryClick={() =>
            revoke.mutate(
              { userId: adminToRevoke.id },
              { onSuccess: () => setAdminToRevoke(null) },
            )
          }
          onClose={() => setAdminToRevoke(null)}
          isLoading={revoke.isPending}
        />
      ) : null}
    </div>
  );
}

export function SuperAdminLicense() {
  return (
    <div className="flex flex-col gap-6" data-testid="super-admin-license">
      <p className="text-sm text-[var(--oh-muted)]">
        <Trans
          i18nKey={I18nKey.LICENSE$GET_FROM_CUSTOMER_CENTER}
          components={[<CustomerCenterLink key="customer-center" />]}
        />
      </p>
      <LicenseSettings />
    </div>
  );
}

/** One titled group of controls on the Super Admin Instance page. */
function InstanceSettingsSection({
  testId,
  title,
  children,
}: {
  testId: string;
  title: string;
  children: ReactNode;
}) {
  const headingId = `${testId}-heading`;
  return (
    <section
      data-testid={testId}
      aria-labelledby={headingId}
      className="flex flex-col gap-6"
    >
      <h2 id={headingId} className="text-base font-semibold text-white">
        {title}
      </h2>
      {children}
    </section>
  );
}

export function SuperAdminInstance() {
  const { t } = useTranslation();
  const { data: config } = useConfig();
  const personalWorkspacesHidden =
    config?.feature_flags?.hide_personal_workspaces === true;
  const { data: setupState } = useSetupState();
  const { mutate: updateSetupState } = useUpdateSetupState();
  const hasGuide = Boolean(setupState?.guide_org_id);
  const {
    mutate: setServiceAccountsEnabled,
    isPending: isSettingServiceAccounts,
  } = useSetServiceAccountsEnabled();
  const { mutate: setAgentProfilesEnabled, isPending: isSettingAgentProfiles } =
    useSetAgentProfilesEnabled();
  const { mutate: setOrgMcpServersEnabled, isPending: isSettingOrgMcpServers } =
    useSetOrgMcpServersEnabled();
  const { mutate: setExternalMcpEnabled, isPending: isSettingExternalMcp } =
    useSetExternalMcpEnabled();
  const { mutate: setFactoriesEnabled, isPending: isSettingFactories } =
    useSetFactoriesEnabled();
  const {
    mutate: setFactoryDashboardsEnabled,
    isPending: isSettingFactoryDashboards,
  } = useSetFactoryDashboardsEnabled();
  const { mutate: setCanvasAppsEnabled, isPending: isSettingCanvasApps } =
    useSetCanvasAppsEnabled();
  const {
    mutate: setOrgSandboxSpecsEnabled,
    isPending: isSettingOrgSandboxSpecs,
  } = useSetOrgSandboxSpecsEnabled();
  const { mutate: setSecretProxyEnabled, isPending: isSettingSecretProxy } =
    useSetSecretProxyEnabled();
  const secretProxyTransportConfigured =
    config?.feature_flags?.secret_proxy_transport_configured === true;
  const { mutate: setAuditLogEnabled, isPending: isSettingAuditLog } =
    useSetAuditLogEnabled();
  const {
    mutate: setGithubRepoSearchScoped,
    isPending: isSettingGithubRepoSearchScope,
  } = useSetGithubRepoSearchScopedToInstallations();

  return (
    <div className="flex flex-col gap-10" data-testid="super-admin-instance">
      <InstanceSettingsSection
        testId="super-admin-instance-section-general"
        title={t(I18nKey.SUPER_ADMIN$INSTANCE_SECTION_GENERAL)}
      >
        <InstanceLogoSetting />
        <InstanceCompanyNameSetting />
        <InstanceOfflineLicense />
        {/* Only the first Super Admin has a guide to show or hide. */}
        <SettingsSwitch
          testId="super-admin-instance-setup-guide"
          isToggled={hasGuide && !setupState?.guide_dismissed}
          isDisabled={!hasGuide}
          onToggle={(show) => updateSetupState({ guide_dismissed: !show })}
        >
          {t(I18nKey.SUPER_ADMIN$INSTANCE_SETUP_GUIDE)}
        </SettingsSwitch>
      </InstanceSettingsSection>
      <InstanceSettingsSection
        testId="super-admin-instance-section-people-access"
        title={t(I18nKey.SUPER_ADMIN$INSTANCE_SECTION_PEOPLE_ACCESS)}
      >
        <div className="flex flex-col gap-1">
          <SettingsSwitch
            isToggled={!personalWorkspacesHidden}
            isDisabled
            onToggle={() => undefined}
          >
            {t(I18nKey.SUPER_ADMIN$INSTANCE_AUTO_ORG)}
          </SettingsSwitch>
          <p className="text-xs text-[var(--oh-muted)]">
            {t(I18nKey.SUPER_ADMIN$INSTANCE_AUTO_ORG_HINT)}
          </p>
        </div>
        <SettingsSwitch
          testId="super-admin-instance-enable-service-accounts"
          isToggled={config?.feature_flags?.enable_service_accounts === true}
          isDisabled={isSettingServiceAccounts}
          onToggle={(enabled) => setServiceAccountsEnabled(enabled)}
        >
          {t(I18nKey.SUPER_ADMIN$INSTANCE_ENABLE_SERVICE_ACCOUNTS)}
        </SettingsSwitch>
        <div className="flex flex-col gap-1">
          <SettingsSwitch
            testId="super-admin-instance-enable-audit-log"
            isToggled={config?.feature_flags?.enable_audit_log === true}
            isDisabled={isSettingAuditLog}
            onToggle={(enabled) => setAuditLogEnabled(enabled)}
          >
            {t(I18nKey.SUPER_ADMIN$INSTANCE_ENABLE_AUDIT_LOG)}
          </SettingsSwitch>
          <p className="text-xs text-[var(--oh-muted)]">
            {t(I18nKey.SUPER_ADMIN$INSTANCE_ENABLE_AUDIT_LOG_HINT)}
          </p>
        </div>
        <InstanceAuditLogRetentionSetting />
      </InstanceSettingsSection>
      <InstanceSettingsSection
        testId="super-admin-instance-section-models-agents"
        title={t(I18nKey.SUPER_ADMIN$INSTANCE_SECTION_MODELS_AGENTS)}
      >
        <SettingsSwitch
          testId="super-admin-instance-enable-agent-profiles"
          isToggled={config?.feature_flags?.enable_agent_profiles_page === true}
          isDisabled={isSettingAgentProfiles}
          onToggle={(enabled) => setAgentProfilesEnabled(enabled)}
        >
          {t(I18nKey.SUPER_ADMIN$INSTANCE_ENABLE_AGENT_PROFILES)}
        </SettingsSwitch>
      </InstanceSettingsSection>
      <InstanceSettingsSection
        testId="super-admin-instance-section-skills"
        title={t(I18nKey.SUPER_ADMIN$POLICY_SKILLS)}
      >
        <OperationalSettingsForm category="skills" />
      </InstanceSettingsSection>
      <InstanceSettingsSection
        testId="super-admin-instance-section-features-integrations"
        title={t(I18nKey.SUPER_ADMIN$INSTANCE_SECTION_FEATURES_INTEGRATIONS)}
      >
        <SettingsSwitch
          testId="super-admin-instance-enable-org-mcp-servers"
          isToggled={config?.feature_flags?.enable_org_mcp_servers === true}
          isDisabled={isSettingOrgMcpServers}
          onToggle={(enabled) => setOrgMcpServersEnabled(enabled)}
        >
          {t(I18nKey.SUPER_ADMIN$INSTANCE_ENABLE_ORG_MCP_SERVERS)}
        </SettingsSwitch>
        <div className="flex flex-col gap-1">
          <SettingsSwitch
            testId="super-admin-instance-enable-external-mcp"
            isToggled={config?.feature_flags?.enable_external_mcp === true}
            isDisabled={isSettingExternalMcp}
            onToggle={(enabled) => setExternalMcpEnabled(enabled)}
          >
            {t(I18nKey.SUPER_ADMIN$INSTANCE_EXTERNAL_MCP_ENABLE)}
          </SettingsSwitch>
          <p className="text-xs text-[var(--oh-muted)]">
            {t(
              config?.feature_flags?.external_mcp_configured === true
                ? I18nKey.SUPER_ADMIN$INSTANCE_EXTERNAL_MCP_HINT
                : I18nKey.SUPER_ADMIN$INSTANCE_EXTERNAL_MCP_NOT_CONFIGURED,
            )}
          </p>
        </div>
        <SettingsSwitch
          testId="super-admin-instance-enable-factories"
          isToggled={config?.feature_flags?.enable_factories === true}
          isDisabled={isSettingFactories}
          onToggle={(enabled) => setFactoriesEnabled(enabled)}
        >
          {t(I18nKey.SUPER_ADMIN$INSTANCE_ENABLE_FACTORIES)}
        </SettingsSwitch>
        <SettingsSwitch
          testId="super-admin-instance-enable-factory-dashboards"
          isToggled={config?.feature_flags?.enable_factory_dashboards === true}
          isDisabled={isSettingFactoryDashboards}
          onToggle={(enabled) => setFactoryDashboardsEnabled(enabled)}
        >
          {t(I18nKey.SUPER_ADMIN$INSTANCE_ENABLE_FACTORY_DASHBOARDS)}
        </SettingsSwitch>
        <SettingsSwitch
          testId="super-admin-instance-enable-canvas-apps"
          isToggled={config?.feature_flags?.enable_canvas_apps === true}
          isDisabled={isSettingCanvasApps}
          onToggle={(enabled) => setCanvasAppsEnabled(enabled)}
        >
          {t(I18nKey.SUPER_ADMIN$INSTANCE_ENABLE_CANVAS_APPS)}
        </SettingsSwitch>
        <div className="flex flex-col gap-1">
          <SettingsSwitch
            testId="super-admin-instance-enable-org-sandbox-specs"
            isToggled={config?.feature_flags?.enable_org_sandbox_specs === true}
            isDisabled={isSettingOrgSandboxSpecs}
            onToggle={(enabled) => setOrgSandboxSpecsEnabled(enabled)}
          >
            {t(I18nKey.SUPER_ADMIN$INSTANCE_ENABLE_ORG_SANDBOX_SPECS)}
          </SettingsSwitch>
          <p className="text-xs text-[var(--oh-muted)]">
            {t(I18nKey.SUPER_ADMIN$INSTANCE_ENABLE_ORG_SANDBOX_SPECS_HINT)}
          </p>
        </div>
        <div className="flex flex-col gap-1">
          <SettingsSwitch
            testId="super-admin-instance-enable-secret-proxy"
            isToggled={config?.feature_flags?.enable_secret_proxy === true}
            isDisabled={isSettingSecretProxy}
            onToggle={(enabled) => setSecretProxyEnabled(enabled)}
          >
            {t(I18nKey.SUPER_ADMIN$INSTANCE_ENABLE_SECRET_PROXY)}
          </SettingsSwitch>
          <p className="text-xs text-[var(--oh-muted)]">
            {t(
              secretProxyTransportConfigured
                ? I18nKey.SUPER_ADMIN$INSTANCE_ENABLE_SECRET_PROXY_HINT
                : I18nKey.SUPER_ADMIN$INSTANCE_SECRET_PROXY_NOT_CONFIGURED,
            )}
          </p>
        </div>
        <div className="flex flex-col gap-1">
          <SettingsSwitch
            testId="super-admin-instance-scope-github-repo-search"
            isToggled={
              config?.feature_flags
                ?.github_scope_repo_search_to_installations === true
            }
            isDisabled={isSettingGithubRepoSearchScope}
            onToggle={(enabled) => setGithubRepoSearchScoped(enabled)}
          >
            {t(I18nKey.SUPER_ADMIN$INSTANCE_SCOPE_GITHUB_REPO_SEARCH)}
          </SettingsSwitch>
          <p className="text-xs text-[var(--oh-muted)]">
            {t(I18nKey.SUPER_ADMIN$INSTANCE_SCOPE_GITHUB_REPO_SEARCH_HINT)}
          </p>
        </div>
        <InstanceGitLabRelaySetting />
      </InstanceSettingsSection>
    </div>
  );
}
