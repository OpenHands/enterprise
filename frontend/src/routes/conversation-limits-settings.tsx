import { SdkSectionPage } from "#/components/features/settings/sdk-settings/sdk-section-page";
import { createPermissionGuard } from "#/utils/org/permission-guard";

/**
 * Personal "Conversation limits" page (enterprise#1876): the conversation
 * settings a new conversation is started with, from the SDK schema's
 * ``general`` section -- max iterations and the default budget per
 * conversation. The budget is copied into each new conversation; it does not
 * edit a running one. Flag-gated by ``enable_conversation_limits_page`` (the
 * settings loader redirects away while it is off).
 */

// Both fields are major-prominence, so the basic tier would render an empty
// form. Open on the tier that holds them.
const getInitialView = () => "advanced" as const;

function ConversationLimitsSettingsScreen() {
  return (
    <SdkSectionPage
      settingsSources={[
        { settingsSource: "conversation_settings", sectionKeys: ["general"] },
      ]}
      getInitialView={getInitialView}
      testId="conversation-limits-settings-screen"
    />
  );
}

export const clientLoader = createPermissionGuard("view_llm_settings");

export default ConversationLimitsSettingsScreen;
