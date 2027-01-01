import React from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router";
import { useTranslation } from "react-i18next";
import { FaChevronLeft } from "react-icons/fa6";
import { ModelSelector } from "#/components/shared/modals/settings/model-selector";
import { createPermissionGuard } from "#/utils/org/permission-guard";
import { requireOrgDefaultsRedirect } from "#/utils/org/saas-redirect-to-org-defaults-guard";
import { useAgentSettingsSchema } from "#/hooks/query/use-agent-settings-schema";
import { useSettings } from "#/hooks/query/use-settings";
import { SettingsInput } from "#/components/features/settings/settings-input";
import { HelpLink } from "#/ui/help-link";
import { useConfig } from "#/hooks/query/use-config";
import { KeyStatusIcon } from "#/components/features/settings/key-status-icon";
import { OpenHandsApiKeyHelp } from "#/components/features/settings/openhands-api-key-help";
import {
  SdkSectionHeaderProps,
  SdkSectionPage,
} from "#/components/features/settings/sdk-settings/sdk-section-page";
import { I18nKey } from "#/i18n/declaration";
import { formControlBackNavButtonClassName } from "#/utils/form-control-classes";
import {
  displayErrorToast,
  displaySuccessToast,
} from "#/utils/custom-toast-handlers";
import { notifySuperAdminSetupStep } from "#/components/features/super-admin/super-admin-setup";
import {
  Settings,
  SettingsSchema,
  SettingsScope,
  SettingsValue,
} from "#/types/settings";
import { extractModelAndProvider } from "#/utils/extract-model-and-provider";
import {
  getVisibleSettingsSections,
  inferInitialView,
  normalizeFieldValue,
  type SettingsView,
} from "#/utils/sdk-settings-schema";
import { DEFAULT_SETTINGS } from "#/services/settings";
import { LlmProfileSummary } from "#/api/settings-service/profiles-service.api";
import { useSaveLlmProfile } from "#/hooks/mutation/use-save-llm-profile";
import { useActivateLlmProfile } from "#/hooks/mutation/use-activate-llm-profile";
import { useRenameLlmProfile } from "#/hooks/mutation/use-rename-llm-profile";
import { useValidateLlmProfile } from "#/hooks/mutation/use-validate-llm-profile";
import {
  useSaveOrgLlmProfile,
  useActivateOrgLlmProfile,
  useRenameOrgLlmProfile,
} from "#/hooks/mutation/use-org-llm-profile-mutations";
import {
  deriveProfileNameFromModel,
  PROFILE_NAME_PATTERN,
} from "#/utils/derive-profile-name";
import { LlmProfilesManager } from "#/components/features/settings/llm-profiles-manager";
import { OrgLlmProfilesManager } from "#/components/features/settings/org-llm-profiles-manager";
import { ProfileNameInput } from "#/components/features/settings/profile-name-input";
import { SettingsDropdownInput } from "#/components/features/settings/settings-dropdown-input";
import { Typography } from "#/ui/typography";
import { providerModelsQueryOptions } from "#/hooks/query/use-provider-models";
import { orgLlmProfileQueryOptions } from "#/hooks/query/use-org-llm-profiles";
import { useOrgTypeAndAccess } from "#/hooks/use-org-type-and-access";
import { useAppMode } from "#/hooks/use-app-mode";
import { usePermission } from "#/hooks/organizations/use-permissions";
import { useProviderConnections } from "#/hooks/query/use-provider-connections";

/** Form-values key for the shared provider connection a profile links to. */
export const LLM_PROVIDER_CONNECTION_KEY = "llm.provider_connection_id";

/** Dropdown sentinel for "no provider connection" (an inline key is used). */
const NO_PROVIDER_CONNECTION = "__none__";

// auth_type/subscription_vendor (SDK 1.29.0) are inert in this form and not BYOK-gated; exclude so they don't leak into Basic.
const LLM_EXCLUDED_KEYS = new Set([
  "llm.model",
  "llm.api_key",
  "llm.base_url",
  LLM_PROVIDER_CONNECTION_KEY,
  "llm.auth_type",
  "llm.subscription_vendor",
]);

// Profile name to save under: the user's name if it matches the backend
// regex, else the model-derived default (the input already warned them).
const resolveProfileName = (
  userInput: string,
  savedModel: string | null,
): string | null => {
  const trimmed = userInput.trim();
  if (PROFILE_NAME_PATTERN.test(trimmed)) return trimmed;
  return savedModel ? deriveProfileNameFromModel(savedModel) : null;
};

const buildModelId = (provider: string | null, model: string | null) => {
  if (!provider || !model) return null;
  return `${provider}/${model}`;
};

const getSchemaFieldDefaultValue = (
  schema: SettingsSchema | null | undefined,
  fieldKey: string,
) =>
  schema?.sections
    .flatMap((section) => section.fields)
    .find((field) => field.key === fieldKey)?.default ?? null;

const KNOWN_PROVIDER_DEFAULT_BASE_URLS: Partial<Record<string, Set<string>>> = {
  openai: new Set(["https://api.openai.com", "https://api.openai.com/v1"]),
};

const normalizeBaseUrl = (baseUrl: string) => {
  try {
    const parsedUrl = new URL(baseUrl);
    const normalizedPath = parsedUrl.pathname.replace(/\/+$/, "") || "";
    return `${parsedUrl.origin}${normalizedPath}`;
  } catch {
    return baseUrl.trim().replace(/\/+$/, "");
  }
};

const isProviderDefaultBaseUrl = (model: string, baseUrl: string) => {
  // For openhands/* models, base_url is server-owned (auto-filled on save) —
  // never treat it as user customization that warrants the advanced view.
  // Accepted edge case: a deliberately customized base_url on an openhands/*
  // model also lands on basic; values are preserved, Advanced is a click away.
  if (model.startsWith("openhands/")) {
    return true;
  }

  const normalizedBaseUrl = normalizeBaseUrl(baseUrl);
  const { provider } = extractModelAndProvider(model);

  if (provider) {
    const knownDefaults = KNOWN_PROVIDER_DEFAULT_BASE_URLS[provider];
    if (knownDefaults) {
      return knownDefaults.has(normalizedBaseUrl);
    }
  }

  return Object.values(KNOWN_PROVIDER_DEFAULT_BASE_URLS).some((knownDefaults) =>
    knownDefaults?.has(normalizedBaseUrl),
  );
};

type ProfileFormMode = "create" | "edit";

// On org defaults the list summary is joined by the profile's stored LLM
// config, so the edit form can hydrate every field from the profile itself.
type EditingProfile = LlmProfileSummary & {
  llm?: Record<string, SettingsValue>;
};

export function LlmSettingsScreen({
  scope = "personal",
}: {
  scope?: SettingsScope;
}) {
  const { t } = useTranslation();
  const [searchParams, setSearchParams] = useSearchParams();
  const queryClient = useQueryClient();

  const { data: settings } = useSettings(scope);
  // The viewer's own launch state, even on org defaults: whether their
  // conversations can start does not depend on which settings page is open.
  const { data: personalSettings } = useSettings("personal");
  const { data: schema } = useAgentSettingsSchema(
    settings?.agent_settings_schema,
  );
  const { data: config } = useConfig();
  const { organizationId } = useOrgTypeAndAccess();
  const { hasPermission } = usePermission();

  const [selectedProvider, setSelectedProvider] = React.useState<string | null>(
    null,
  );
  const hasHydratedInitialPersonalSaasViewRef = React.useRef(false);
  // Captured during buildPayload so onSaveSuccess can derive a profile name
  // from the exact model that was just persisted.
  const lastSavedModelRef = React.useRef<string | null>(null);
  // Whether the user typed a new API key this save — drives the backend's
  // preserve_existing_api_key so a blank key field keeps the profile's key.
  const lastSavedApiKeyTypedRef = React.useRef(false);
  // Whether this save edited an existing org profile. The org form can't
  // show object fields (e.g. extra_headers), so the backend must keep the
  // edited profile's own values instead of snapshotting the org defaults'.
  const lastSaveWasOrgProfileEditRef = React.useRef(false);

  const saveProfile = useSaveLlmProfile();
  const activateProfile = useActivateLlmProfile();
  const renameProfile = useRenameLlmProfile();
  const { mutateAsync: validateLlmProfile } = useValidateLlmProfile();

  const saveOrgProfile = useSaveOrgLlmProfile(organizationId);
  const activateOrgProfile = useActivateOrgLlmProfile(organizationId);
  const renameOrgProfile = useRenameOrgLlmProfile(organizationId);

  // Controls whether the LLM form or the Profiles list is shown. Flipping
  // this unmounts the inactive branch, so the SdkSectionPage re-hydrates
  // its view from ``initialViewHint`` when coming back from profiles.
  // Enable profiles for personal settings and org defaults. Org members can
  // view org profiles, but only admins/owners can create or manage them.
  const shouldShowProfilesForScope = scope === "personal" || scope === "org";
  const canManageProfilesForScope =
    scope === "personal" || hasPermission("edit_llm_settings");
  const [showProfiles, setShowProfiles] = React.useState(
    shouldShowProfilesForScope,
  );
  // User-supplied profile name. Empty → fall back to deriveProfileNameFromModel
  // in handleSaveSuccess. Reset on every form open so a stale name from the
  // previous Add doesn't leak in.
  const [profileName, setProfileName] = React.useState("");
  // Distinguishes Add Profile (blank create form, opens on basic) from Edit
  // (form hydrated from the clicked profile). Null when no form is open.
  const [profileFormMode, setProfileFormMode] =
    React.useState<ProfileFormMode | null>(null);
  // The profile summary the edit form was opened with — the source of truth
  // for the form's initial model/base_url instead of the active settings.
  const [editingProfile, setEditingProfile] =
    React.useState<EditingProfile | null>(null);
  // Snapshotted on form open so we can flag the form dirty when the user
  // edits *only* the name — the SDK section page tracks the LLM fields but
  // not the profile-name input that lives outside its schema.
  const [initialProfileName, setInitialProfileName] = React.useState("");
  // When the user clicks Basic / Advanced / All from inside the profiles
  // view, we want the LLM form to open on *that* tier — not whatever the
  // schema happened to infer. We stash the choice here and consume it in
  // getInitialView below.
  const [initialViewHint, setInitialViewHint] =
    React.useState<SettingsView | null>(null);

  const isProfilesView = shouldShowProfilesForScope && showProfiles;
  const isOrgProfileMode = scope === "org";

  const defaultModel = String(
    (DEFAULT_SETTINGS.agent_settings?.llm as Record<string, unknown>)?.model ??
      "",
  );

  const isSaasMode = config?.app_mode === "saas";
  const { isEnterpriseCloud, isEnterpriseSelfHosted } = useAppMode();
  const noDefaultModel =
    isEnterpriseSelfHosted && personalSettings?.no_default_model === true;

  // OHE installs can disable BYOK via OH_ALLOW_USER_LLM_CONFIGURATION; absent
  // (SaaS / existing installs) means allowed. This hides the *editing* UI for
  // custom model / base URL / API key only — saved BYOK settings keep working
  // at runtime, and the managed model dropdown stays fully functional.
  const allowUserLlmConfiguration =
    config?.feature_flags?.allow_user_llm_configuration !== false;
  // Without a LiteLLM gateway the openhands provider is OpenHands Cloud with
  // the user's own key, so it takes an API key like any other provider.
  const litellmEnabled = config?.feature_flags?.enable_litellm ?? true;

  // The "llm" key exists under both the openhands and acp union variants;
  // this page targets openhands.
  const llmFields = React.useMemo(
    () =>
      schema?.sections
        .filter(
          (section) =>
            section.key === "llm" &&
            (section.variant == null || section.variant === "openhands"),
        )
        .flatMap((section) => section.fields) ?? [],
    [schema],
  );

  // Org defaults are saved as a merge patch into plain JSON settings: only
  // the API key is encrypted, and object values merge instead of replacing.
  // Secret and object fields can't be stored faithfully, so don't offer them.
  const excludedKeys = React.useMemo(
    () =>
      scope === "org"
        ? new Set([
            ...LLM_EXCLUDED_KEYS,
            ...llmFields
              .filter((field) => field.secret || field.value_type === "object")
              .map((field) => field.key),
          ])
        : LLM_EXCLUDED_KEYS,
    [llmFields, scope],
  );

  // What an org profile form starts from: the profile's own config, or
  // schema defaults for a new one. Undefined keeps the settings-derived values.
  const profileLlm = React.useMemo<
    Record<string, SettingsValue> | undefined
  >(() => {
    if (scope !== "org") return undefined;
    return profileFormMode === "create" ? {} : editingProfile?.llm;
  }, [editingProfile, profileFormMode, scope]);

  // Provider connections are org-scoped and admin-managed: only the
  // org-defaults form links a profile to one, only users who can edit org
  // profiles see the selector, and managed (no-BYOK) installs — which already
  // hide the inline API key / base URL inputs — skip the whole feature.
  const showProviderConnection =
    scope === "org" && canManageProfilesForScope && allowUserLlmConfiguration;
  // This form fetches the list only when the selector is in play; the org
  // profiles list fetches it separately (for every member) to label groups.
  const { data: providerConnections } = useProviderConnections(
    showProviderConnection ? organizationId : null,
  );
  // Memoized so the header render callback below isn't rebuilt on every
  // render while the query is disabled or still loading (`data` undefined).
  const connectionOptions = React.useMemo(
    () => providerConnections ?? [],
    [providerConnections],
  );

  React.useEffect(() => {
    // An open profile form owns the provider selection (blank for create,
    // profile-derived for edit) — don't let the active settings override it.
    if (profileFormMode !== null && !showProfiles) {
      return;
    }
    if (settings?.llm_model) {
      const { provider } = extractModelAndProvider(settings.llm_model);
      setSelectedProvider(provider || null);
    }
  }, [profileFormMode, settings?.llm_model, showProfiles]);

  React.useEffect(() => {
    const checkout = searchParams.get("checkout");

    if (checkout === "success") {
      displaySuccessToast(t(I18nKey.SUBSCRIPTION$SUCCESS));
      setSearchParams({});
    } else if (checkout === "cancel") {
      displayErrorToast(t(I18nKey.SUBSCRIPTION$FAILURE));
      setSearchParams({});
    }
  }, [searchParams, setSearchParams, t]);

  const infoMessageKey = React.useMemo((): I18nKey | null => {
    if (!isSaasMode) return null;
    return scope === "org"
      ? I18nKey.SETTINGS$ORG_DEFAULTS_INFO
      : I18nKey.SETTINGS$PERSONAL_AGENT_INFO;
  }, [isSaasMode, scope]);

  const getInitialView = React.useCallback(
    (
      currentSettings: Settings,
      filteredSchema: SettingsSchema,
    ): SettingsView => {
      // Without BYOK there is nothing for the advanced/all tiers to reveal in
      // the custom header, so always land on the managed model dropdown.
      if (!allowUserLlmConfiguration) {
        return "basic";
      }

      // A hint set by the Profiles mirror-strip beats every other rule —
      // the user explicitly asked for this tier when leaving profiles.
      if (initialViewHint) {
        return initialViewHint;
      }

      // Edit opens on the tier the clicked profile needs — its values, not
      // the active settings, are what the form is hydrated with.
      if (profileFormMode === "edit" && editingProfile) {
        // Saving from a lower tier resets minor fields, so a profile that
        // overrides any must open where they are visible.
        if (
          profileLlm &&
          inferInitialView(
            { ...currentSettings, agent_settings: { llm: profileLlm } },
            {
              ...filteredSchema,
              sections: getVisibleSettingsSections(
                filteredSchema,
                {},
                "all",
                excludedKeys,
              ),
            },
          ) === "all"
        ) {
          return "all";
        }

        const profileModel = editingProfile.model ?? "";
        const profileBaseUrl = editingProfile.base_url?.trim() ?? "";
        const hasCustomProfileBaseUrl =
          profileBaseUrl.length > 0 &&
          !isProviderDefaultBaseUrl(profileModel, profileBaseUrl);
        return hasCustomProfileBaseUrl ? "advanced" : "basic";
      }

      // Personal SaaS users land on Available Models first; the form is mounted
      // on-demand (Add / Edit). The first form mount per session should still
      // default to basic so users aren't dropped straight into advanced/all even
      // if the active profile has complex fields.
      if (
        isSaasMode &&
        scope !== "org" &&
        !hasHydratedInitialPersonalSaasViewRef.current
      ) {
        hasHydratedInitialPersonalSaasViewRef.current = true;
        return "basic";
      }

      // Create always starts on basic — the inference below reads the
      // *active* settings and would otherwise open advanced for users
      // whose current config has a custom model or base URL.
      if (profileFormMode === "create") {
        return "basic";
      }

      const schemaView = inferInitialView(currentSettings, filteredSchema);
      if (schemaView !== "basic") {
        return schemaView;
      }

      const currentModel = currentSettings.llm_model ?? "";
      const trimmedBaseUrl = currentSettings.llm_base_url?.trim() ?? "";
      const hasCustomBaseUrl =
        trimmedBaseUrl.length > 0 &&
        !isProviderDefaultBaseUrl(currentModel, trimmedBaseUrl);

      return hasCustomBaseUrl ? "all" : "basic";
    },
    [
      allowUserLlmConfiguration,
      editingProfile,
      excludedKeys,
      initialViewHint,
      isSaasMode,
      profileFormMode,
      profileLlm,
      scope,
    ],
  );

  const buildHeader = React.useCallback(
    ({ values, isDisabled, view, onChange }: SdkSectionHeaderProps) => {
      const modelValue =
        typeof values["llm.model"] === "string" ? values["llm.model"] : "";
      const baseUrlValue =
        typeof values["llm.base_url"] === "string"
          ? values["llm.base_url"]
          : "";
      const derivedProvider = modelValue
        ? extractModelAndProvider(modelValue).provider || null
        : null;
      const activeProvider =
        view === "basic"
          ? (selectedProvider ?? derivedProvider)
          : derivedProvider;
      const shouldUseOpenHandsKey =
        isSaasMode && litellmEnabled && activeProvider === "openhands";
      // The OpenHands key help links to OpenHands Cloud keys/pricing — only
      // meaningful on enterprise cloud or without a LiteLLM gateway, not on
      // self-hosted managed installs.
      const showOpenHandsApiKeyHelp =
        (isEnterpriseCloud || !litellmEnabled) &&
        modelValue.startsWith("openhands/") &&
        allowUserLlmConfiguration;
      // While editing, the set-but-unfetchable key indicator must reflect
      // the clicked profile, not whichever profile is currently active.
      const apiKeySet =
        profileFormMode === "edit" && editingProfile
          ? editingProfile.api_key_set
          : settings?.llm_api_key_set;

      // A profile linked to a provider connection reads its api_key / base_url
      // from that connection (resolved read-at-use), so the inline key + base
      // URL inputs are hidden. Include the linked case in showConnectionSelector
      // so a profile pointing at an orphaned connection (deleted out from under
      // it) still exposes a control to unlink.
      const connectionValue =
        typeof values[LLM_PROVIDER_CONNECTION_KEY] === "string"
          ? values[LLM_PROVIDER_CONNECTION_KEY]
          : "";
      const isLinkedToConnection = Boolean(connectionValue);
      // Only call a link orphaned once the list has actually loaded, so a
      // still-loading list never flashes the raw id as the selected option.
      const isOrphanedLink =
        isLinkedToConnection &&
        providerConnections !== undefined &&
        !connectionOptions.some((c) => c.id === connectionValue);
      const showConnectionSelector =
        showProviderConnection &&
        (isLinkedToConnection || connectionOptions.length > 0);
      // Linked, but this form can't change the link (personal scope, or no
      // edit rights): say where the credentials come from instead of silently
      // hiding the key / base URL inputs.
      const renderLinkedNotice = () =>
        isLinkedToConnection && !showConnectionSelector ? (
          <p
            data-testid="llm-provider-connection-notice"
            className="text-sm text-[var(--oh-muted)]"
          >
            {t(I18nKey.SETTINGS$PROVIDER_CONNECTION_LINKED_NOTICE)}
          </p>
        ) : null;

      const renderConnectionSelector = () => (
        <SettingsDropdownInput
          testId="llm-provider-connection-input"
          name={LLM_PROVIDER_CONNECTION_KEY}
          label={t(I18nKey.SETTINGS$PROVIDER_CONNECTION_SELECT_LABEL)}
          showOptionalTag
          items={[
            {
              key: NO_PROVIDER_CONNECTION,
              label: t(I18nKey.SETTINGS$PROVIDER_CONNECTION_NONE),
            },
            ...connectionOptions.map((connection) => ({
              key: connection.id,
              label: connection.display_name,
            })),
            // Surface an orphaned link as its own option so the dropdown
            // reflects it and the user can clear it.
            ...(isOrphanedLink
              ? [{ key: connectionValue, label: connectionValue }]
              : []),
          ]}
          selectedKey={connectionValue || NO_PROVIDER_CONNECTION}
          isClearable={false}
          isDisabled={isDisabled}
          onSelectionChange={(selectedKey) => {
            const next =
              typeof selectedKey === "string" &&
              selectedKey !== NO_PROVIDER_CONNECTION
                ? selectedKey
                : "";
            onChange(LLM_PROVIDER_CONNECTION_KEY, next);
          }}
        />
      );

      const renderApiKeyInput = (testId: string, helpTestId: string) => {
        // Managed installs: the admin owns provider keys on the bundled
        // proxy; users never enter one.
        if (!allowUserLlmConfiguration) {
          return null;
        }

        if (shouldUseOpenHandsKey) {
          return null;
        }

        // A linked connection supplies the key; don't collect an inline one.
        if (isLinkedToConnection) {
          return null;
        }

        return (
          <>
            <SettingsInput
              testId={testId}
              label={t(I18nKey.SETTINGS_FORM$API_KEY)}
              type="password"
              className="w-full"
              value={
                typeof values["llm.api_key"] === "string"
                  ? values["llm.api_key"]
                  : ""
              }
              placeholder={apiKeySet ? "<hidden>" : ""}
              onChange={(value) => onChange("llm.api_key", value)}
              isDisabled={isDisabled}
              startContent={
                apiKeySet ? <KeyStatusIcon isSet={apiKeySet} /> : undefined
              }
            />

            <HelpLink
              testId={helpTestId}
              text={t(I18nKey.SETTINGS$DONT_KNOW_API_KEY)}
              linkText={t(I18nKey.SETTINGS$CLICK_FOR_INSTRUCTIONS)}
              href="https://docs.openhands.dev/usage/local-setup#getting-an-api-key"
            />
          </>
        );
      };

      const profileNamePlaceholder =
        deriveProfileNameFromModel(modelValue) ?? "";

      return (
        <div className="flex flex-col gap-6">
          {infoMessageKey ? (
            <Typography.Paragraph
              testId="llm-settings-info-message"
              className="text-sm text-tertiary-alt"
            >
              {t(infoMessageKey)}
            </Typography.Paragraph>
          ) : null}

          {canManageProfilesForScope ? (
            <ProfileNameInput
              testId="llm-profile-name-input"
              ruleTestId="llm-profile-name-rule"
              value={profileName}
              placeholder={profileNamePlaceholder}
              onChange={setProfileName}
              isDisabled={isDisabled}
              isOptional
            />
          ) : null}

          {view === "basic" || !allowUserLlmConfiguration ? (
            <div
              className="flex flex-col gap-6"
              data-testid="llm-settings-form-basic"
            >
              <ModelSelector
                currentModel={modelValue || undefined}
                onChange={(provider, model) => {
                  setSelectedProvider(provider);
                  const nextModel = buildModelId(provider, model);
                  if (nextModel) {
                    onChange("llm.model", nextModel);
                  }
                }}
                wrapperClassName="!flex-col !gap-6"
                isDisabled={isDisabled}
              />

              {showOpenHandsApiKeyHelp ? (
                <OpenHandsApiKeyHelp testId="openhands-api-key-help" />
              ) : null}

              {showConnectionSelector
                ? renderConnectionSelector()
                : renderLinkedNotice()}

              {/* A blank create form has no provider yet — rendering the key
                  input only to remove it when a managed provider is picked is
                  jarring, so wait until a provider is actually selected. */}
              {activeProvider
                ? renderApiKeyInput(
                    "llm-api-key-input",
                    "llm-api-key-help-anchor",
                  )
                : null}
            </div>
          ) : (
            <div
              className="flex flex-col gap-6"
              data-testid="llm-settings-form-advanced"
            >
              <SettingsInput
                testId="llm-custom-model-input"
                label={t(I18nKey.SETTINGS$CUSTOM_MODEL)}
                type="text"
                className="w-full"
                value={modelValue}
                placeholder={defaultModel}
                onChange={(value) => onChange("llm.model", value)}
                isDisabled={isDisabled}
              />

              {showOpenHandsApiKeyHelp ? (
                <OpenHandsApiKeyHelp testId="openhands-api-key-help-2" />
              ) : null}

              {showConnectionSelector
                ? renderConnectionSelector()
                : renderLinkedNotice()}

              {/* A linked connection supplies the base URL; hide the inline
                  field so the user isn't prompted to override it. */}
              {isLinkedToConnection ? null : (
                <SettingsInput
                  testId="base-url-input"
                  label={t(I18nKey.SETTINGS$BASE_URL)}
                  type="text"
                  className="w-full"
                  value={baseUrlValue}
                  placeholder="https://api.openai.com"
                  onChange={(value) => onChange("llm.base_url", value)}
                  isDisabled={isDisabled}
                />
              )}

              {renderApiKeyInput(
                "llm-api-key-input",
                "llm-api-key-help-anchor-advanced",
              )}
            </div>
          )}
        </div>
      );
    },
    [
      allowUserLlmConfiguration,
      editingProfile,
      infoMessageKey,
      isEnterpriseCloud,
      isSaasMode,
      litellmEnabled,
      defaultModel,
      profileFormMode,
      profileName,
      scope,
      selectedProvider,
      settings?.llm_api_key_set,
      canManageProfilesForScope,
      connectionOptions,
      providerConnections,
      showProviderConnection,
      t,
    ],
  );

  const buildPayload = React.useCallback(
    (
      defaultPayload: Record<string, unknown>,
      context: {
        values: Record<string, string | boolean>;
        view: SettingsView;
      },
    ) => {
      // defaultPayload is the wrapped diff (e.g.
      // `{ agent_settings_diff: { llm: { model: "gpt-4" } } }`); we only
      // mutate the inner `llm` object below.
      const agentSettings = structuredClone(
        (defaultPayload.agent_settings_diff as Record<string, unknown>) ?? {},
      );

      const modelValue =
        typeof context.values["llm.model"] === "string"
          ? context.values["llm.model"]
          : "";
      const derivedProvider = modelValue
        ? extractModelAndProvider(modelValue).provider || null
        : null;
      const activeProvider =
        context.view === "basic"
          ? (selectedProvider ?? derivedProvider)
          : derivedProvider;
      const shouldUseOpenHandsKey =
        isSaasMode && litellmEnabled && activeProvider === "openhands";

      const llm = (agentSettings.llm ?? {}) as Record<string, unknown>;
      if (shouldUseOpenHandsKey) {
        delete llm.api_key;
      }

      // A profile linked to a provider connection reads its api_key / base_url
      // from that connection (resolved read-at-use), so never persist inline
      // values for them — strip any the diff picked up and clear base_url.
      const connectionValue =
        typeof context.values[LLM_PROVIDER_CONNECTION_KEY] === "string"
          ? context.values[LLM_PROVIDER_CONNECTION_KEY]
          : "";
      const isLinkedToConnection = Boolean(connectionValue);
      if (isLinkedToConnection) {
        delete llm.api_key;
        llm.base_url = null;
        agentSettings.llm = llm;
      }

      if (context.view === "basic" && llm.model !== undefined) {
        // Don't clobber a just-cleared base_url (linked connection) with the
        // schema default — the connection owns the URL now.
        if (!isLinkedToConnection) {
          llm.base_url = getSchemaFieldDefaultValue(schema, "llm.base_url");
        }
        agentSettings.llm = llm;
      }

      // The form owns the link. `provider_connection_id` is a MAJOR-prominence
      // field, so the basic-view payload resets it to null (see
      // buildSdkSettingsPayloadForView), and edit hydrates it without marking
      // it dirty. Persist the form's value explicitly whenever the form is or
      // was linked — so a linked profile stays linked (even when edited from a
      // scope that can't change the link) and unlinking clears it — and leave
      // the field out of the payload otherwise.
      if (connectionValue || editingProfile?.provider_connection_id) {
        llm.provider_connection_id = connectionValue || null;
        agentSettings.llm = llm;
      }

      // Edit hydrates from the profile without marking fields dirty, so a
      // diff-only save would snapshot the *active* settings over the profile.
      // Persist the form's model/base_url explicitly when they aren't dirty.
      if (profileFormMode === "edit") {
        if (llm.model === undefined && modelValue) {
          llm.model = modelValue;
        }
        if (llm.base_url === undefined) {
          const baseUrlValue =
            typeof context.values["llm.base_url"] === "string"
              ? context.values["llm.base_url"].trim()
              : "";
          llm.base_url = baseUrlValue || null;
        }
        agentSettings.llm = llm;
      }

      // Untouched fields aren't in the diff, so the profile snapshot would
      // take them from whatever the org settings last held. Write what the
      // form was hydrated from instead.
      if (profileLlm) {
        llmFields.forEach((field) => {
          const name = field.key.slice("llm.".length);
          if (!excludedKeys.has(field.key) && !(name in llm)) {
            llm[name] = profileLlm[name] ?? field.default ?? null;
          }
        });
        agentSettings.llm = llm;
      }

      // Remember the model currently shown in the form — this is what the
      // user is saving regardless of whether `llm.model` was toggled dirty
      // this turn. ``defaultPayload`` only includes dirty fields, so
      // falling back to ``context.values`` makes the profile auto-creation
      // fire on same-value re-saves (e.g. save → delete profile → save
      // again).
      lastSavedModelRef.current = modelValue || null;
      // Managed OpenHands keys are omitted from the payload and preserved server-side.
      const typedApiKey =
        typeof context.values["llm.api_key"] === "string"
          ? context.values["llm.api_key"].trim()
          : "";
      lastSavedApiKeyTypedRef.current =
        !shouldUseOpenHandsKey && typedApiKey.length > 0;
      lastSaveWasOrgProfileEditRef.current =
        scope === "org" && profileFormMode === "edit";

      return { agent_settings_diff: agentSettings };
    },
    [
      editingProfile,
      excludedKeys,
      isSaasMode,
      litellmEnabled,
      llmFields,
      profileFormMode,
      profileLlm,
      schema,
      scope,
      selectedProvider,
    ],
  );

  const handleSaveSuccess = React.useCallback(async () => {
    const name = resolveProfileName(profileName, lastSavedModelRef.current);

    const shouldSaveProfile =
      canManageProfilesForScope &&
      (scope === "personal" || (scope === "org" && organizationId)) &&
      name;

    if (shouldSaveProfile) {
      try {
        const useOrgHooks = scope === "org";

        // Editing an existing profile and renaming it via the form should
        // rename the record in place rather than spawning a new one and
        // leaving the original orphaned.
        if (initialProfileName && initialProfileName !== name) {
          if (useOrgHooks) {
            await renameOrgProfile.mutateAsync({
              name: initialProfileName,
              newName: name,
            });
          } else {
            await renameProfile.mutateAsync({
              name: initialProfileName,
              newName: name,
            });
          }
        }
        // Omit `llm` → backend snapshots the just-saved agent_settings.llm.
        // When the user typed no key, the snapshot would carry the *active*
        // settings' key — preserve_existing_api_key keeps the profile's own.
        const request = {
          include_secrets: true,
          preserve_existing_api_key: !lastSavedApiKeyTypedRef.current,
        };
        if (useOrgHooks) {
          await saveOrgProfile.mutateAsync({
            name,
            // Editing keeps the profile's own object fields (extra_headers),
            // which the org form can't show and so never puts in the defaults.
            request: lastSaveWasOrgProfileEditRef.current
              ? { ...request, preserve_existing_extra_headers: true }
              : request,
          });
          await activateOrgProfile.mutateAsync(name);
          notifySuperAdminSetupStep("add-llm");
        } else {
          await saveProfile.mutateAsync({ name, request });
          await activateProfile.mutateAsync(name);
        }
      } catch {
        // Best-effort: the settings save already succeeded. Profile cap
        // (HTTP 409) and transient errors are surfaced on the Profiles page.
      }
    }

    setProfileName("");
    setInitialProfileName("");
    setInitialViewHint(null);
    setProfileFormMode(null);
    setEditingProfile(null);
    setShowProfiles(true);
  }, [
    activateProfile,
    activateOrgProfile,
    canManageProfilesForScope,
    initialProfileName,
    organizationId,
    profileName,
    renameProfile,
    renameOrgProfile,
    saveProfile,
    saveOrgProfile,
    scope,
  ]);

  // Personal profiles are checked against the provider before the settings
  // save; only a definite "invalid" verdict stops it.
  const checkLlmBeforeSave = React.useCallback(
    async (payload: Record<string, unknown>) => {
      const diff = payload.agent_settings_diff as
        Record<string, unknown> | undefined;
      // The save renames the edited profile before saving, so its stored key
      // is looked up under the original name.
      const name =
        initialProfileName ||
        resolveProfileName(profileName, lastSavedModelRef.current) ||
        "draft";
      const verdict = await validateLlmProfile({
        name,
        request: {
          llm: (diff?.llm ?? {}) as Record<string, unknown>,
          preserve_existing_api_key: !lastSavedApiKeyTypedRef.current,
        },
      });
      if (verdict?.valid === false) {
        displayErrorToast(
          t(I18nKey.SETTINGS$LLM_VALIDATION_FAILED, {
            message: verdict.error?.message || verdict.error?.type,
          }),
        );
        return false;
      }
      return true;
    },
    [initialProfileName, profileName, t, validateLlmProfile],
  );

  // Legacy profiles can store a hidden catalog alias (e.g. a pre-rename
  // proxy route). When the alias maps to a visible model, hydrate the edit
  // form with that canonical id so the dropdown shows a real selection.
  const resolveCanonicalModel = async (model: string): Promise<string> => {
    const { provider, model: modelName } = extractModelAndProvider(model);
    if (!provider) return model;
    try {
      const models = await queryClient.fetchQuery(
        providerModelsQueryOptions(provider),
      );
      const match = models.find((m) => m.name === modelName);
      if (match?.hidden && match.canonical) {
        return `${provider}/${match.canonical}`;
      }
    } catch {
      // Catalog unavailable — open with the stored model.
    }
    return model;
  };

  const openForm = async (
    view: SettingsView | null,
    profile: LlmProfileSummary | null = null,
  ) => {
    // The profiles list passes the profile only when editing; Add Profile
    // opens a blank create form.
    let editProfile: EditingProfile | null = profile;
    if (editProfile?.model) {
      // Resolved *before* the form opens: SdkSectionPage re-hydrates (and
      // resets dirty state) whenever the initial-value overrides change, so
      // a post-mount translation could clobber in-progress user edits.
      const canonicalModel = await resolveCanonicalModel(editProfile.model);
      if (canonicalModel !== editProfile.model) {
        editProfile = { ...editProfile, model: canonicalModel };
      }
    }
    // Only the BYOK tiers show fields beyond the list summary.
    if (
      editProfile &&
      scope === "org" &&
      organizationId &&
      allowUserLlmConfiguration
    ) {
      try {
        const { llm } = await queryClient.fetchQuery(
          orgLlmProfileQueryOptions(organizationId, editProfile.name),
        );
        editProfile = {
          ...editProfile,
          llm: llm as Record<string, SettingsValue>,
        };
      } catch {
        // Profile unavailable — open from the list summary.
      }
    }
    const isEdit = editProfile !== null;
    setProfileFormMode(isEdit ? "edit" : "create");
    setEditingProfile(editProfile);
    setProfileName(editProfile?.name ?? "");
    setInitialProfileName(editProfile?.name ?? "");
    setInitialViewHint(view);
    // Blank for create; the edited profile's provider for edit.
    setSelectedProvider(
      editProfile?.model
        ? extractModelAndProvider(editProfile.model).provider || null
        : null,
    );
    setShowProfiles(false);
  };

  // Create starts from a clean slate; edit hydrates from the clicked
  // profile rather than from the active settings.
  const profileFormInitialValueOverrides = React.useMemo(() => {
    const profileLlmValues = profileLlm
      ? Object.fromEntries(
          llmFields
            .filter((field) => !excludedKeys.has(field.key))
            .map((field) => [
              field.key,
              normalizeFieldValue(
                field,
                profileLlm[field.key.slice("llm.".length)],
              ),
            ]),
        )
      : {};
    if (profileFormMode === "create") {
      return {
        agent_settings: {
          ...profileLlmValues,
          "llm.model": "",
          "llm.api_key": "",
          "llm.base_url": "",
          [LLM_PROVIDER_CONNECTION_KEY]: "",
        },
      };
    }
    if (profileFormMode === "edit" && editingProfile) {
      const fieldDefault = (fieldKey: string) =>
        String(getSchemaFieldDefaultValue(schema, fieldKey) ?? "");
      return {
        agent_settings: {
          ...profileLlmValues,
          "llm.model": editingProfile.model ?? fieldDefault("llm.model"),
          // The stored key can't be fetched; the profile's api_key_set
          // drives the <hidden> placeholder instead.
          "llm.api_key": "",
          "llm.base_url":
            editingProfile.base_url ?? fieldDefault("llm.base_url"),
          // Hydrate the connection link from the profile so the dropdown
          // reflects it on open and unlinking marks the field dirty.
          [LLM_PROVIDER_CONNECTION_KEY]:
            editingProfile.provider_connection_id ?? "",
        },
      };
    }
    return undefined;
  }, [
    editingProfile,
    excludedKeys,
    llmFields,
    profileFormMode,
    profileLlm,
    schema,
  ]);

  if (isProfilesView) {
    if (isOrgProfileMode) {
      if (!organizationId) {
        return null;
      }
      return (
        <OrgLlmProfilesManager
          orgId={organizationId}
          canManage={canManageProfilesForScope}
          showProviderConnections={showProviderConnection}
          onAddProfile={
            canManageProfilesForScope ? () => openForm(null) : undefined
          }
          onEditProfile={
            canManageProfilesForScope
              ? (profile) => openForm(null, profile)
              : undefined
          }
          noDefaultModel={noDefaultModel}
        />
      );
    }
    return (
      <LlmProfilesManager
        onAddProfile={() => openForm(null)}
        onEditProfile={(profile) => openForm(null, profile)}
        noDefaultModel={noDefaultModel}
      />
    );
  }

  // Sub-page back affordance when profiles are enabled, so the form view follows
  // the second-level settings pattern.
  const backToProfiles = shouldShowProfilesForScope ? (
    <button
      data-testid="llm-back-to-profiles"
      type="button"
      onClick={() => {
        setInitialViewHint(null);
        setProfileFormMode(null);
        setEditingProfile(null);
        setShowProfiles(true);
      }}
      className={formControlBackNavButtonClassName}
    >
      <FaChevronLeft size={12} aria-hidden="true" />
      {t(I18nKey.SETTINGS$BACK_TO_LLM_LIST)}
    </button>
  ) : null;

  return (
    <div className="flex flex-col gap-4">
      {backToProfiles}
      <SdkSectionPage
        scope={scope}
        settingsSources={[
          {
            settingsSource: "agent_settings",
            sectionKeys: ["llm"],
            excludeKeys: excludedKeys,
            // The "llm" key exists under both the openhands and acp union
            // variants; target openhands so the acp duplicate is dropped.
            variant: "openhands",
          },
        ]}
        header={buildHeader}
        buildPayload={buildPayload}
        beforeSave={scope === "personal" ? checkLlmBeforeSave : undefined}
        // The profile form can always be saved: it snapshots the current LLM
        // config as a profile, and the name is optional — it falls back to a
        // model-derived default in handleSaveSuccess. So don't gate Save on the
        // settings fields being dirty. This matters in SaaS managed mode, where
        // the model is fixed and there's no editable API key, leaving the form
        // pristine and Save stuck disabled.
        extraDirty={canManageProfilesForScope}
        onSaveSuccess={handleSaveSuccess}
        getInitialView={getInitialView}
        initialValueOverrides={profileFormInitialValueOverrides}
        // A new profile starts blank and can't be saved until a model is
        // chosen — saving a model-less create form would only churn the
        // active settings without producing a profile.
        isSaveDisabled={({ values }) =>
          profileFormMode === "create" &&
          !(
            typeof values["llm.model"] === "string" &&
            values["llm.model"].trim().length > 0
          )
        }
        // Advanced (custom model + base URL) only exists under BYOK; gate the
        // toggle on it so Basic/Advanced aren't identical when BYOK is off.
        forceShowAdvancedView={allowUserLlmConfiguration}
        allowAdvancedView={allowUserLlmConfiguration}
        // SaaS/OHE hide the All tier, except on org defaults: only admins
        // reach that form, and BYOK must be on for it to mean anything.
        allowAllView={
          !isSaasMode || (scope === "org" && allowUserLlmConfiguration)
        }
        testId="llm-settings-screen"
      />
    </div>
  );
}

const orgDefaultsRedirectGuard = requireOrgDefaultsRedirect(
  "/settings/org-defaults",
);
const llmPermissionGuard = createPermissionGuard("view_llm_settings");

export const clientLoader = async (args: { request: Request }) => {
  const blocked = await orgDefaultsRedirectGuard(args);
  if (blocked) return blocked;
  return llmPermissionGuard(args);
};

export default LlmSettingsScreen;
