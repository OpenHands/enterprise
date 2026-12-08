import { useState } from "react";
import { useTranslation } from "react-i18next";
import { OrgModal } from "#/components/shared/modals/org-modal";
import { SettingsInput } from "#/components/features/settings/settings-input";
import { SettingsSwitch } from "#/components/features/settings/settings-switch";
import type {
  McpAllowlistEntry,
  McpAllowlistEntryFields,
} from "#/api/mcp-allowlist-service/mcp-allowlist.types";
import { I18nKey } from "#/i18n/declaration";

interface McpAllowlistEntryModalProps {
  /** The entry being edited; absent when adding one. */
  entry?: McpAllowlistEntry;
  isLoading: boolean;
  onSubmit: (fields: McpAllowlistEntryFields) => void;
  onClose: () => void;
}

export function McpAllowlistEntryModal({
  entry,
  isLoading,
  onSubmit,
  onClose,
}: McpAllowlistEntryModalProps) {
  const { t } = useTranslation();
  const [host, setHost] = useState(entry?.host_pattern ?? "");
  const [path, setPath] = useState(entry?.path_prefix ?? "/");
  const [port, setPort] = useState(entry ? String(entry.port) : "");
  const [description, setDescription] = useState(entry?.description ?? "");
  const [allowHttp, setAllowHttp] = useState(entry?.scheme === "http");
  const [enabled, setEnabled] = useState(entry?.enabled ?? true);

  const submit = () =>
    onSubmit({
      scheme: allowHttp ? "http" : "https",
      host_pattern: host.trim(),
      port: port.trim() ? Number(port) : null,
      path_prefix: path.trim() || "/",
      description: description.trim() || null,
      enabled,
    });

  return (
    <OrgModal
      testId="super-admin-mcp-allowlist-modal"
      title={t(
        entry
          ? I18nKey.SUPER_ADMIN$MCP_ALLOWLIST_EDIT_TITLE
          : I18nKey.SUPER_ADMIN$MCP_ALLOWLIST_ADD_TITLE,
      )}
      primaryButtonText={t(I18nKey.BUTTON$SAVE)}
      primaryButtonTestId="super-admin-mcp-allowlist-modal-submit"
      secondaryButtonText={t(I18nKey.BUTTON$CANCEL)}
      secondaryButtonTestId="super-admin-mcp-allowlist-modal-cancel"
      onPrimaryClick={submit}
      onClose={onClose}
      isLoading={isLoading}
      isPrimaryDisabled={!host.trim()}
    >
      <div className="flex w-full flex-col gap-3">
        <SettingsInput
          testId="super-admin-mcp-allowlist-host"
          type="text"
          label={t(I18nKey.SUPER_ADMIN$MCP_ALLOWLIST_FIELD_HOST)}
          placeholder={t(
            I18nKey.SUPER_ADMIN$MCP_ALLOWLIST_FIELD_HOST_PLACEHOLDER,
          )}
          value={host}
          onChange={setHost}
        />
        <SettingsInput
          testId="super-admin-mcp-allowlist-path"
          type="text"
          label={t(I18nKey.SUPER_ADMIN$MCP_ALLOWLIST_FIELD_PATH)}
          placeholder={t(
            I18nKey.SUPER_ADMIN$MCP_ALLOWLIST_FIELD_PATH_PLACEHOLDER,
          )}
          value={path}
          onChange={setPath}
        />
        <SettingsInput
          testId="super-admin-mcp-allowlist-port"
          type="number"
          min={1}
          max={65535}
          showOptionalTag
          label={t(I18nKey.SUPER_ADMIN$MCP_ALLOWLIST_FIELD_PORT)}
          placeholder={t(
            I18nKey.SUPER_ADMIN$MCP_ALLOWLIST_FIELD_PORT_PLACEHOLDER,
          )}
          value={port}
          onChange={setPort}
        />
        <SettingsInput
          testId="super-admin-mcp-allowlist-description"
          type="text"
          showOptionalTag
          label={t(I18nKey.SUPER_ADMIN$MCP_ALLOWLIST_FIELD_DESCRIPTION)}
          value={description}
          onChange={setDescription}
        />
        <SettingsSwitch
          testId="super-admin-mcp-allowlist-http"
          isToggled={allowHttp}
          onToggle={setAllowHttp}
        >
          {t(I18nKey.SUPER_ADMIN$MCP_ALLOWLIST_FIELD_HTTP)}
        </SettingsSwitch>
        <SettingsSwitch
          testId="super-admin-mcp-allowlist-enabled"
          isToggled={enabled}
          onToggle={setEnabled}
        >
          {t(I18nKey.SUPER_ADMIN$MCP_ALLOWLIST_FIELD_ENABLED)}
        </SettingsSwitch>
      </div>
    </OrgModal>
  );
}
