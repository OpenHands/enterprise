import { useState } from "react";
import { useTranslation } from "react-i18next";
import { OrgModal } from "#/components/shared/modals/org-modal";
import { SettingsInput } from "#/components/features/settings/settings-input";
import { SettingsSwitch } from "#/components/features/settings/settings-switch";
import type {
  ProxyAllowlistEntry,
  ProxyAllowlistEntryFields,
} from "#/api/proxy-allowlist-service/proxy-allowlist.types";
import { PROXY_ALLOWLIST_PURPOSES } from "#/api/proxy-allowlist-service/proxy-allowlist.types";
import { I18nKey } from "#/i18n/declaration";
import { formControlNativeSelectClassName } from "#/utils/form-control-classes";
import { purposeLabel } from "./proxy-allowlist-purposes";

interface ProxyAllowlistEntryModalProps {
  /** The entry being edited; absent when adding one. */
  entry?: ProxyAllowlistEntry;
  isLoading: boolean;
  onSubmit: (fields: ProxyAllowlistEntryFields) => void;
  onClose: () => void;
}

export function ProxyAllowlistEntryModal({
  entry,
  isLoading,
  onSubmit,
  onClose,
}: ProxyAllowlistEntryModalProps) {
  const { t } = useTranslation();
  const [purpose, setPurpose] = useState(
    entry?.purpose ?? PROXY_ALLOWLIST_PURPOSES[0],
  );
  const [host, setHost] = useState(entry?.host_pattern ?? "");
  const [path, setPath] = useState(entry?.path_prefix ?? "/");
  const [port, setPort] = useState(entry ? String(entry.port) : "");
  const [description, setDescription] = useState(entry?.description ?? "");
  const [allowHttp, setAllowHttp] = useState(entry?.scheme === "http");
  const [enabled, setEnabled] = useState(entry?.enabled ?? true);

  const submit = () =>
    onSubmit({
      purpose,
      scheme: allowHttp ? "http" : "https",
      host_pattern: host.trim(),
      port: port.trim() ? Number(port) : null,
      path_prefix: path.trim() || "/",
      description: description.trim() || null,
      enabled,
    });

  return (
    <OrgModal
      testId="super-admin-proxy-allowlist-modal"
      title={t(
        entry
          ? I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_EDIT_TITLE
          : I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_ADD_TITLE,
      )}
      primaryButtonText={t(I18nKey.BUTTON$SAVE)}
      primaryButtonTestId="super-admin-proxy-allowlist-modal-submit"
      secondaryButtonText={t(I18nKey.BUTTON$CANCEL)}
      secondaryButtonTestId="super-admin-proxy-allowlist-modal-cancel"
      onPrimaryClick={submit}
      onClose={onClose}
      isLoading={isLoading}
      isPrimaryDisabled={!host.trim()}
    >
      <div className="flex w-full flex-col gap-3">
        <label className="flex w-full min-w-0 flex-col gap-2.5">
          <span className="text-sm">
            {t(I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_FIELD_PURPOSE)}
          </span>
          <select
            data-testid="super-admin-proxy-allowlist-purpose"
            className={formControlNativeSelectClassName}
            value={purpose}
            onChange={(event) => setPurpose(event.target.value)}
          >
            {[...new Set([...PROXY_ALLOWLIST_PURPOSES, purpose])].map(
              (option) => (
                <option key={option} value={option}>
                  {purposeLabel(t, option)}
                </option>
              ),
            )}
          </select>
        </label>
        <SettingsInput
          testId="super-admin-proxy-allowlist-host"
          type="text"
          label={t(I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_FIELD_HOST)}
          placeholder={t(
            I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_FIELD_HOST_PLACEHOLDER,
          )}
          value={host}
          onChange={setHost}
        />
        <SettingsInput
          testId="super-admin-proxy-allowlist-path"
          type="text"
          label={t(I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_FIELD_PATH)}
          placeholder={t(
            I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_FIELD_PATH_PLACEHOLDER,
          )}
          value={path}
          onChange={setPath}
        />
        <SettingsInput
          testId="super-admin-proxy-allowlist-port"
          type="number"
          min={1}
          max={65535}
          showOptionalTag
          label={t(I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_FIELD_PORT)}
          placeholder={t(
            I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_FIELD_PORT_PLACEHOLDER,
          )}
          value={port}
          onChange={setPort}
        />
        <SettingsInput
          testId="super-admin-proxy-allowlist-description"
          type="text"
          showOptionalTag
          label={t(I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_FIELD_DESCRIPTION)}
          value={description}
          onChange={setDescription}
        />
        <SettingsSwitch
          testId="super-admin-proxy-allowlist-http"
          isToggled={allowHttp}
          onToggle={setAllowHttp}
        >
          {t(I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_FIELD_HTTP)}
        </SettingsSwitch>
        <SettingsSwitch
          testId="super-admin-proxy-allowlist-enabled"
          isToggled={enabled}
          onToggle={setEnabled}
        >
          {t(I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_FIELD_ENABLED)}
        </SettingsSwitch>
      </div>
    </OrgModal>
  );
}
