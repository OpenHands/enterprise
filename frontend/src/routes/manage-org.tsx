import React from "react";
import { Trash2 } from "lucide-react";
import { useTranslation } from "react-i18next";
import { useOrganization } from "#/hooks/query/use-organization";
import { useMe } from "#/hooks/query/use-me";
import { useConfig } from "#/hooks/query/use-config";
import { I18nKey } from "#/i18n/declaration";
import { usePermission } from "#/hooks/organizations/use-permissions";
import { createPermissionGuard } from "#/utils/org/permission-guard";
import { DeleteOrgConfirmationModal } from "#/components/features/org/delete-org-confirmation-modal";
import { GitConversationRouting } from "#/components/features/org/git-conversation-routing";
import { ChangeOrgNameModal } from "#/components/features/org/change-org-name-modal";
import { BrandButton } from "#/components/features/settings/brand-button";
import { SettingsSwitch } from "#/components/features/settings/settings-switch";
import { SettingsDropdownInput } from "#/components/features/settings/settings-dropdown-input";
import { useSandboxSpecs } from "#/hooks/query/use-sandbox-specs";
import { useUpdateOrgDefaultSandboxSpec } from "#/hooks/mutation/use-update-org-default-sandbox-spec";
import { useOrganizations } from "#/hooks/query/use-organizations";
import { useGitClaims } from "#/hooks/query/use-git-organizations";
import { useUpdateSharedConversationDiscovery } from "#/hooks/mutation/use-update-shared-conversation-discovery";
import { useUpdateAllHandsMode } from "#/hooks/mutation/use-update-all-hands-mode";
import { mutateWithToast } from "#/utils/mutate-with-toast";
import { extractErrorMessage } from "#/utils/extract-error-message";
import { Text } from "#/ui/typography";
import { cn } from "#/utils/utils";
import {
  formControlHeightClassName,
  formControlRadiusClassName,
  formControlBorderClassName,
  formControlSurfaceClassName,
} from "#/utils/form-control-classes";

export const clientLoader = createPermissionGuard("view_billing");

function ManageOrg() {
  const { t } = useTranslation();
  const { data: me } = useMe();
  const { data: organization } = useOrganization();
  const { data: config } = useConfig();
  const { data: orgsData } = useOrganizations();

  const { hasPermission } = usePermission();
  const updateSharedConversationDiscovery =
    useUpdateSharedConversationDiscovery();
  const updateAllHandsMode = useUpdateAllHandsMode();
  const updateDefaultSandboxSpec = useUpdateOrgDefaultSandboxSpec();
  const { data: sandboxSpecsPage, isLoading: sandboxSpecsLoading } =
    useSandboxSpecs();

  const [changeOrgNameFormVisible, setChangeOrgNameFormVisible] =
    React.useState(false);
  const [deleteOrgConfirmationVisible, setDeleteOrgConfirmationVisible] =
    React.useState(false);

  const canChangeOrgName = !!me && hasPermission("change_organization_name");
  const canDeleteOrg = !!me && hasPermission("delete_organization");
  const canManageOrgClaims = !!me && hasPermission("manage_org_claims");
  // Organization > Sandbox Access sets the default with the allowed specs
  // (OHE-4441), so this one only shows while that page is off.
  const canEditDefaultSandboxSpec =
    !!me &&
    hasPermission("edit_org_settings") &&
    config?.feature_flags?.enable_sandbox_selector === true &&
    config?.feature_flags?.enable_org_sandbox_specs !== true;
  // The Shared Conversations list only exists in team orgs.
  const canEditSharedConversationDiscovery =
    !!me &&
    hasPermission("edit_org_settings") &&
    !!organization &&
    organization.is_personal !== true;
  // All Hands Mode is for automations that run as a service account, which
  // only team orgs have, and only while service accounts are turned on. It is
  // a Super Admin beta: the switch shows only while that flag is on.
  const canEditAllHandsMode =
    !!me &&
    hasPermission("edit_org_settings") &&
    !!organization &&
    organization.is_personal !== true &&
    config?.feature_flags?.enable_service_accounts === true &&
    config?.feature_flags?.enable_all_hands_mode === true;
  // On a self-hosted install a git claim is optional: without one, Git
  // events reach every org with a matching automation and resolver
  // conversations follow the org the user last worked in. A claim made in an
  // earlier release still routes to its org, so the section shows only to
  // an org that holds one, to disconnect it.
  const gitClaimsAreOptional =
    config?.feature_flags?.deployment_mode === "self_hosted";
  const { data: gitClaims } = useGitClaims({
    enabled: gitClaimsAreOptional && canManageOrgClaims,
  });
  const holdsGitClaim = Array.isArray(gitClaims) && gitClaims.length > 0;
  // Elsewhere, in org-only installs with a single visible org, git claims
  // are not needed while the server routes unclaimed automation events to
  // the default org: resolver conversations follow the user's current org.
  // That fallback depends on the team orgs in the install, not on the orgs
  // this user sees, so the server reports it. The section reappears as
  // soon as a second team org exists, when claims become the routing
  // mechanism again.
  const hideGitConversationRouting = gitClaimsAreOptional
    ? !holdsGitClaim
    : config?.feature_flags?.hide_personal_workspaces === true &&
      orgsData?.defaultOrgFallbackActive === true &&
      orgsData?.organizations?.length === 1 &&
      orgsData.organizations[0]?.is_personal !== true;

  const handleToggleSharedConversationDiscovery = async (value: boolean) => {
    await mutateWithToast(updateSharedConversationDiscovery, value, {
      success: false,
      error: (err) => extractErrorMessage(err, t(I18nKey.ERROR$GENERIC)),
    }).catch(() => null);
  };

  const handleToggleAllHandsMode = async (value: boolean) => {
    await mutateWithToast(updateAllHandsMode, value, {
      success: false,
      error: (err) => extractErrorMessage(err, t(I18nKey.ERROR$GENERIC)),
    }).catch(() => null);
  };

  const handleDefaultSandboxSpecChange = async (key: React.Key | null) => {
    await mutateWithToast(
      updateDefaultSandboxSpec,
      key === null ? null : String(key),
      {
        success: false,
        error: (err) => extractErrorMessage(err, t(I18nKey.ERROR$GENERIC)),
      },
    ).catch(() => null);
  };

  return (
    <div
      data-testid="manage-org-screen"
      className="flex w-full flex-col items-start gap-6"
    >
      {changeOrgNameFormVisible && (
        <ChangeOrgNameModal
          onClose={() => setChangeOrgNameFormVisible(false)}
        />
      )}
      {deleteOrgConfirmationVisible && (
        <DeleteOrgConfirmationModal
          onClose={() => setDeleteOrgConfirmationVisible(false)}
        />
      )}

      <div data-testid="org-name" className="flex w-full flex-col gap-2.5">
        <span className="text-sm">{t(I18nKey.ORG$ORGANIZATION_NAME)}</span>

        <div
          className={cn(
            formControlHeightClassName,
            formControlRadiusClassName,
            formControlBorderClassName,
            formControlSurfaceClassName,
            "flex w-full items-center justify-between px-3 text-sm text-white",
          )}
        >
          <span className="min-w-0 truncate text-white">
            {organization?.name}
          </span>
          {canChangeOrgName && (
            <button
              type="button"
              onClick={() => setChangeOrgNameFormVisible(true)}
              className="shrink-0 cursor-pointer text-sm font-normal leading-5 text-[var(--oh-muted)] transition-[color] duration-75 hover:text-white motion-reduce:transition-none"
            >
              {t(I18nKey.ORG$CHANGE)}
            </button>
          )}
        </div>
      </div>

      {canEditDefaultSandboxSpec && (
        <div className="mt-2 flex w-full flex-col gap-2 border-t border-[var(--oh-border)] pt-6">
          <SettingsDropdownInput
            testId="org-default-sandbox-spec-input"
            name="org-default-sandbox-spec-input"
            label={t(I18nKey.ORG$DEFAULT_SANDBOX_SPEC)}
            placeholder={t(I18nKey.ORG$DEFAULT_SANDBOX_SPEC_PLACEHOLDER)}
            items={(sandboxSpecsPage?.items ?? []).map((spec) => ({
              key: spec.id,
              label: spec.name ?? spec.id,
            }))}
            selectedKey={organization?.default_sandbox_spec_name ?? null}
            isClearable
            isLoading={sandboxSpecsLoading}
            isDisabled={updateDefaultSandboxSpec.isPending}
            onSelectionChange={handleDefaultSandboxSpecChange}
            wrapperClassName="w-full min-w-0"
          />
          <p className="text-xs text-tertiary-alt">
            {t(I18nKey.ORG$DEFAULT_SANDBOX_SPEC_HINT)}
          </p>
        </div>
      )}

      {canEditSharedConversationDiscovery && (
        <div className="mt-2 w-full border-t border-[var(--oh-border)] pt-6">
          <SettingsSwitch
            testId="discover-shared-conversations-switch"
            isToggled={
              organization?.enable_shared_conversation_discovery !== false
            }
            onToggle={handleToggleSharedConversationDiscovery}
            isDisabled={updateSharedConversationDiscovery.isPending}
            hint={t(I18nKey.ORG$DISCOVER_SHARED_CONVERSATIONS_HINT)}
          >
            {t(I18nKey.ORG$DISCOVER_SHARED_CONVERSATIONS)}
          </SettingsSwitch>
        </div>
      )}

      {canEditAllHandsMode && (
        <div className="mt-2 w-full border-t border-[var(--oh-border)] pt-6">
          <SettingsSwitch
            testId="all-hands-mode-switch"
            isToggled={organization?.enable_all_hands_mode === true}
            onToggle={handleToggleAllHandsMode}
            isDisabled={updateAllHandsMode.isPending}
            hint={t(I18nKey.ORG$ALL_HANDS_MODE_HINT)}
          >
            {t(I18nKey.ORG$ALL_HANDS_MODE)}
          </SettingsSwitch>
        </div>
      )}

      {canManageOrgClaims && !hideGitConversationRouting && (
        <div className="mt-2 w-full border-t border-[var(--oh-border)] pt-6">
          <GitConversationRouting existingClaimsOnly={gitClaimsAreOptional} />
        </div>
      )}

      {canDeleteOrg && (
        <section
          data-testid="delete-org-bar"
          className="mt-auto flex w-full flex-col items-stretch gap-3 border-t border-[var(--oh-border)] pt-6"
        >
          <Text className="text-lg font-medium text-white">
            {t(I18nKey.ORG$DANGER_ZONE)}
          </Text>
          <div className="flex items-center justify-between gap-4 rounded-xl border border-[color:rgba(231,106,94,0.3)] bg-[color:rgba(231,106,94,0.08)] px-4 py-3">
            <p className="min-w-0 text-sm leading-5 text-[var(--oh-color-danger)]">
              {t(I18nKey.ORG$DANGER_ZONE_DELETE_BAR)}
            </p>
            <BrandButton
              type="button"
              variant="danger"
              className="shrink-0"
              startContent={<Trash2 className="h-4 w-4" />}
              onClick={() => setDeleteOrgConfirmationVisible(true)}
            >
              {t(I18nKey.ORG$DELETE_ORGANIZATION)}
            </BrandButton>
          </div>
        </section>
      )}
    </div>
  );
}

export default ManageOrg;
