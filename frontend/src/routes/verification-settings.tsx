import React from "react";
import {
  SdkSectionHeaderProps,
  SdkSectionPage,
} from "#/components/features/settings/sdk-settings/sdk-section-page";
import {
  ORG_REQUIRED_VERIFICATION_FIELD_KEYS,
  RequireConfirmationSwitch,
  RequiredByOrganizationNotice,
} from "#/components/features/settings/verification-settings/org-verification-requirement";
import { VerificationSettingsInputsSkeleton } from "#/components/features/settings/verification-settings/verification-settings-inputs-skeleton";
import { usePermission } from "#/hooks/organizations/use-permissions";
import { useConfig } from "#/hooks/query/use-config";
import { useSettings } from "#/hooks/query/use-settings";
import { SettingsScope } from "#/types/settings";
import { SettingsFormValues } from "#/utils/sdk-settings-schema";
import { createPermissionGuard } from "#/utils/org/permission-guard";
import { requireOrgDefaultsRedirect } from "#/utils/org/saas-redirect-to-org-defaults-guard";

// Defensive de-dup: agent_settings.verification still carries
// `confirmation_mode` and `security_analyzer` for back-compat, but the SDK
// deprecated them in 1.17.0 (see VerificationSettings field validators in
// openhands-sdk) and moved the canonical copies to ConversationSettings.
// Render only the conversation-source versions so these fields don't show
// up twice on the page.
//
// TODO: drop this set once openhands-sdk 1.22.0 lands and the deprecated
// VerificationSettings.{confirmation_mode,security_analyzer} fields are
// fully removed.
const CONVERSATION_OWNED_AGENT_VERIFICATION_FIELD_KEYS = new Set([
  "verification.confirmation_mode",
  "verification.security_analyzer",
]);

export function VerificationSettingsScreen({
  scope = "personal",
  renderTopContent,
  testId = "verification-settings-screen",
}: {
  scope?: SettingsScope;
  renderTopContent?: () => React.ReactNode;
  testId?: string;
}) {
  const { data: settings } = useSettings(scope);
  const { data: config } = useConfig();
  const { hasPermission } = usePermission();

  // "Require confirmation" is an Enterprise organization switch: it exists on
  // the org-defaults page of the SaaS server only.
  const isOrgRequirementScope = scope === "org" && config?.app_mode === "saas";
  const canEditOrgRequirement =
    isOrgRequirementScope && hasPermission("edit_llm_settings");
  const savedOrgRequirement = settings?.require_verification_confirmation;

  const [requireConfirmation, setRequireConfirmation] = React.useState(
    savedOrgRequirement === true,
  );
  React.useEffect(() => {
    setRequireConfirmation(savedOrgRequirement === true);
  }, [savedOrgRequirement]);
  const orgRequirementDirty =
    isOrgRequirementScope &&
    requireConfirmation !== (savedOrgRequirement === true);
  // The switch is hidden while confirmation mode is off, so it can't be on then.
  const effectiveRequirement = (values: SettingsFormValues) =>
    requireConfirmation && values.confirmation_mode === true;

  // Where a locked member lands: in SaaS the clientLoader below redirects
  // personal Verification to Organization Defaults > Verification whenever an
  // org is active, so members normally see the read-only org page (second
  // branch of showRequiredNotice). This personal-scope lock is the fallback
  // for when that redirect fails open (config or org lookup failed): the
  // server already clamped the values; show them locked and never send them.
  const isLockedByOrganization =
    scope === "personal" && !!settings?.org_verification_requirement;
  // Read-only org-defaults view: a member without edit_llm_settings. A row
  // with the switch on but confirmation off imposes no floor on the server,
  // so it shows no notice either.
  const showRequiredNotice =
    isLockedByOrganization ||
    (isOrgRequirementScope &&
      !canEditOrgRequirement &&
      savedOrgRequirement === true &&
      settings?.confirmation_mode === true);

  const renderHeader = () => (
    <>
      {renderTopContent?.()}
      {showRequiredNotice ? <RequiredByOrganizationNotice /> : null}
    </>
  );
  const hasHeader = !!renderTopContent || showRequiredNotice;

  const renderFieldAddon = (
    fieldKey: string,
    { values, isDisabled }: SdkSectionHeaderProps,
  ) =>
    canEditOrgRequirement &&
    fieldKey === "confirmation_mode" &&
    values.confirmation_mode === true ? (
      <RequireConfirmationSwitch
        isToggled={requireConfirmation}
        isDisabled={isDisabled}
        onToggle={setRequireConfirmation}
      />
    ) : null;

  return (
    <SdkSectionPage
      scope={scope}
      settingsSources={[
        {
          settingsSource: "conversation_settings",
          sectionKeys: ["verification"],
        },
        {
          settingsSource: "agent_settings",
          sectionKeys: ["verification"],
          excludeKeys: CONVERSATION_OWNED_AGENT_VERIFICATION_FIELD_KEYS,
        },
      ]}
      header={hasHeader ? renderHeader : undefined}
      renderFieldAddon={renderFieldAddon}
      lockedFieldKeys={
        isLockedByOrganization
          ? ORG_REQUIRED_VERIFICATION_FIELD_KEYS
          : undefined
      }
      extraDirty={orgRequirementDirty}
      buildPayload={
        isOrgRequirementScope
          ? (payload, { values }) => {
              const next = effectiveRequirement(values);
              return next !== (savedOrgRequirement === true)
                ? { ...payload, require_verification_confirmation: next }
                : payload;
            }
          : undefined
      }
      loadingSkeleton={
        <VerificationSettingsInputsSkeleton showOrgBanner={scope === "org"} />
      }
      testId={testId}
    />
  );
}

const orgDefaultsRedirectGuard = requireOrgDefaultsRedirect(
  "/settings/org-defaults/verification",
);
const verificationPermissionGuard = createPermissionGuard("view_llm_settings");

export const clientLoader = async (args: { request: Request }) => {
  const blocked = await orgDefaultsRedirectGuard(args);
  if (blocked) return blocked;
  return verificationPermissionGuard(args);
};

export default VerificationSettingsScreen;
