import { OrgDefaultsBanner } from "#/components/features/settings/org-defaults-banner";
import { SdkSectionPage } from "#/components/features/settings/sdk-settings/sdk-section-page";
import { createPermissionGuard } from "#/utils/org/permission-guard";

const renderOrgDefaultsBanner = () => <OrgDefaultsBanner />;

// Both fields are major-prominence, so the basic tier would render an empty
// form. Open on the tier that holds them.
const getInitialView = () => "advanced" as const;

/**
 * Organization Defaults > Conversation limits (enterprise#1876): the org's
 * default conversation settings, which a member inherits until they save a
 * personal value. Members without ``edit_llm_settings`` see it read-only
 * (``SdkSectionPage`` disables Save).
 */
function OrgDefaultConversationLimitsSettingsScreen() {
  return (
    <SdkSectionPage
      scope="org"
      settingsSources={[
        { settingsSource: "conversation_settings", sectionKeys: ["general"] },
      ]}
      header={renderOrgDefaultsBanner}
      getInitialView={getInitialView}
      testId="org-default-conversation-limits-settings-screen"
    />
  );
}

export const clientLoader = createPermissionGuard("view_llm_settings");

export default OrgDefaultConversationLimitsSettingsScreen;
