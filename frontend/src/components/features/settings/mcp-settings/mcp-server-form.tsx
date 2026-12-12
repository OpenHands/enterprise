import React from "react";
import { useTranslation } from "react-i18next";
import { I18nKey } from "#/i18n/declaration";
import { SettingsInput } from "../settings-input";
import { SettingsDropdownInput } from "../settings-dropdown-input";
import { BrandButton } from "../brand-button";
import { OptionalTag } from "../optional-tag";
import { cn } from "#/utils/utils";
import { formControlMultilineFieldClassName } from "#/utils/form-control-classes";
import type { MCPAuthCredential } from "#/types/settings";

type MCPServerType = "sse" | "stdio" | "shttp";
type RemoteAuthMode = "none" | "bearer" | "header" | "oauth2";

interface MCPServerConfig {
  id: string;
  type: MCPServerType;
  name?: string;
  url?: string;
  api_key?: string;
  auth?: MCPAuthCredential;
  timeout?: number;
  command?: string;
  args?: string[];
  env?: Record<string, string>;
}

export interface TestMessage {
  ok: boolean;
  text: string;
}

/** The authentication method a stored remote server opens on. */
function getAuthMode(server?: MCPServerConfig): RemoteAuthMode {
  if (server?.auth?.strategy === "oauth2") return "oauth2";
  if (server?.auth?.strategy === "header") return "header";
  return server?.api_key ? "bearer" : "none";
}

/** Parse `KEY=value` lines, one per line, into an env map. */
export function parseEnvironmentVariables(
  envString: string,
): Record<string, string> {
  const env: Record<string, string> = {};
  const input = envString.trim();
  if (!input) return env;

  for (const line of input.split("\n")) {
    const trimmed = line.trim();
    const eq = trimmed.indexOf("=");
    const key = eq >= 0 ? trimmed.substring(0, eq).trim() : "";
    if (trimmed && eq !== -1 && key) {
      env[key] = trimmed.substring(eq + 1).trim();
    }
  }
  return env;
}

/** Format an env map as `KEY=value` lines, one per line. */
export function formatEnvironmentVariables(
  env?: Record<string, string>,
): string {
  if (!env) return "";
  return Object.entries(env)
    .map(([key, value]) => `${key}=${value}`)
    .join("\n");
}

interface MCPServerFormProps {
  mode: "add" | "edit";
  server?: MCPServerConfig;
  existingServers?: MCPServerConfig[];
  /** Names the organization's MCP server listings already use (OHE-3091):
   * a personal server of the same name would hide the organization's. */
  reservedNames?: string[];
  onSubmit: (server: MCPServerConfig) => void;
  onCancel: () => void;
  onTest?: (server: MCPServerConfig) => void;
  isTestPending?: boolean;
  testMessage?: TestMessage | null;
  /** The OAuth sign-in that precedes the save is running. */
  isAuthorizing?: boolean;
  /** Why the last OAuth sign-in failed, if it did. */
  signInError?: string | null;
}

export function MCPServerForm({
  mode,
  server,
  existingServers,
  reservedNames,
  onSubmit,
  onCancel,
  onTest,
  isTestPending = false,
  testMessage = null,
  isAuthorizing = false,
  signInError = null,
}: MCPServerFormProps) {
  const { t } = useTranslation();
  const [serverType, setServerType] = React.useState<MCPServerType>(
    server?.type || "sse",
  );
  const initialAuthMode = getAuthMode(server);
  const [authMode, setAuthMode] =
    React.useState<RemoteAuthMode>(initialAuthMode);
  const [error, setError] = React.useState<string | null>(null);
  const formRef = React.useRef<HTMLFormElement>(null);

  const storedHeaders =
    server?.auth?.strategy === "header" ? server.auth.headers : undefined;
  const storedOAuth =
    server?.auth?.strategy === "oauth2"
      ? server.auth.authentication
      : undefined;
  const storedOAuthField = (key: string): string => {
    const value = storedOAuth?.[key];
    if (Array.isArray(value)) return value.join(" ");
    return typeof value === "string" ? value : "";
  };

  const serverTypeOptions = [
    { key: "sse", label: t(I18nKey.SETTINGS$MCP_SERVER_TYPE_SSE) },
    { key: "stdio", label: t(I18nKey.SETTINGS$MCP_SERVER_TYPE_STDIO) },
    { key: "shttp", label: t(I18nKey.SETTINGS$MCP_SERVER_TYPE_SHTTP) },
  ];
  const authModeOptions = [
    { key: "none", label: t(I18nKey.SETTINGS$MCP_ORG_AUTH_NONE) },
    { key: "bearer", label: t(I18nKey.SETTINGS$MCP_ORG_AUTH_BEARER) },
    { key: "header", label: t(I18nKey.SETTINGS$MCP_ORG_AUTH_HEADER) },
    { key: "oauth2", label: t(I18nKey.SETTINGS$MCP_ORG_AUTH_OAUTH) },
  ];

  const validateUrl = (url: string): string | null => {
    if (!url) return t(I18nKey.SETTINGS$MCP_ERROR_URL_REQUIRED);
    try {
      const urlObj = new URL(url);
      if (!["http:", "https:"].includes(urlObj.protocol)) {
        return t(I18nKey.SETTINGS$MCP_ERROR_URL_INVALID_PROTOCOL);
      }
    } catch {
      return t(I18nKey.SETTINGS$MCP_ERROR_URL_INVALID);
    }
    return null;
  };

  const validateName = (name: string): string | null => {
    if (!name) return t(I18nKey.SETTINGS$MCP_ERROR_NAME_REQUIRED);
    if (!/^[a-zA-Z0-9_-]+$/.test(name)) {
      return t(I18nKey.SETTINGS$MCP_ERROR_NAME_INVALID);
    }
    return null;
  };

  const validateNameUniqueness = (name: string): string | null => {
    if (!existingServers) return null;
    const shouldCheckUniqueness =
      mode === "add" || (mode === "edit" && server?.name !== name);
    if (!shouldCheckUniqueness) return null;

    // Every server type shares one name space: the name is the mcp_config
    // key, and the agent sees it on the server's tools.
    const lower = name.toLowerCase();
    const taken = existingServers.some(
      (s) => s.id !== server?.id && s.name?.toLowerCase() === lower,
    );
    if (taken) {
      return t(I18nKey.SETTINGS$MCP_ERROR_NAME_DUPLICATE);
    }
    if (reservedNames?.includes(name)) {
      return t(I18nKey.SETTINGS$MCP_ERROR_NAME_RESERVED_BY_ORG);
    }
    return null;
  };

  const validateCommand = (command: string): string | null => {
    if (!command) return t(I18nKey.SETTINGS$MCP_ERROR_COMMAND_REQUIRED);
    if (command.includes(" ")) {
      return t(I18nKey.SETTINGS$MCP_ERROR_COMMAND_NO_SPACES);
    }
    return null;
  };

  const validateUrlUniqueness = (url: string): string | null => {
    if (!existingServers) return null;
    const originalUrl = server?.url;
    const changed = mode === "add" || (mode === "edit" && originalUrl !== url);
    if (!changed) return null;
    const exists = existingServers.some(
      (s) => (s.type === "sse" || s.type === "shttp") && s.url === url,
    );
    if (exists) return t(I18nKey.SETTINGS$MCP_ERROR_URL_DUPLICATE);
    return null;
  };

  const validateEnvFormat = (
    envString: string,
    errorKey: I18nKey = I18nKey.SETTINGS$MCP_ERROR_ENV_INVALID_FORMAT,
  ): string | null => {
    if (!envString.trim()) return null;
    const lines = envString.split("\n");
    for (let i = 0; i < lines.length; i += 1) {
      const trimmed = lines[i].trim();
      if (trimmed) {
        const eq = trimmed.indexOf("=");
        if (eq === -1) return t(errorKey);
        const key = trimmed.substring(0, eq).trim();
        if (!key) return t(errorKey);
      }
    }
    return null;
  };

  /**
   * The headers typed in the form. Header names are case-insensitive, so a
   * name that differs only in case from one the server already has is saved
   * under the stored spelling: a save matches headers by exact name and would
   * otherwise store both spellings.
   */
  const parseHeaders = (headerString: string): Record<string, string> => {
    const storedNames = Object.keys(storedHeaders ?? {});
    const storedSpelling = (name: string) =>
      storedNames.includes(name)
        ? name
        : (storedNames.find(
            (stored) => stored.toLowerCase() === name.toLowerCase(),
          ) ?? name);
    return Object.fromEntries(
      Object.entries(parseEnvironmentVariables(headerString)).map(
        ([name, value]) => [storedSpelling(name), value],
      ),
    );
  };

  const validateHeaders = (headerString: string): string | null => {
    if (!headerString.trim()) {
      return t(I18nKey.SETTINGS$MCP_ERROR_HEADER_REQUIRED);
    }
    const formatError = validateEnvFormat(
      headerString,
      I18nKey.SETTINGS$MCP_ERROR_HEADER_INVALID_FORMAT,
    );
    if (formatError) return formatError;

    // A save keeps every stored header it does not name, so a header left
    // out here would stay on the server.
    const headers = parseHeaders(headerString);
    const removed = Object.keys(storedHeaders ?? {}).some(
      (key) => !(key in headers),
    );
    return removed ? t(I18nKey.SETTINGS$MCP_ERROR_HEADER_REMOVAL) : null;
  };

  const validateTimeout = (timeoutStr: string): string | null => {
    if (!timeoutStr.trim()) return null;

    const timeout = parseInt(timeoutStr.trim(), 10);
    if (Number.isNaN(timeout)) {
      return t(I18nKey.SETTINGS$MCP_ERROR_TIMEOUT_INVALID_NUMBER);
    }
    if (timeout <= 0) {
      return t(I18nKey.SETTINGS$MCP_ERROR_TIMEOUT_POSITIVE);
    }
    if (timeout > 3600) {
      return t(I18nKey.SETTINGS$MCP_ERROR_TIMEOUT_MAX_EXCEEDED);
    }
    return null;
  };

  const validateStdioServer = (formData: FormData): string | null => {
    const name = formData.get("name")?.toString().trim() || "";
    const command = formData.get("command")?.toString().trim() || "";
    const envString = formData.get("env")?.toString() || "";

    const nameError = validateName(name);
    if (nameError) return nameError;

    const uniquenessError = validateNameUniqueness(name);
    if (uniquenessError) return uniquenessError;

    const commandError = validateCommand(command);
    if (commandError) return commandError;

    const envError = validateEnvFormat(envString);
    if (envError) return envError;

    return null;
  };

  const validateForm = (formData: FormData): string | null => {
    if (serverType === "sse" || serverType === "shttp") {
      const url = formData.get("url")?.toString().trim() || "";
      const urlError = validateUrl(url);
      if (urlError) return urlError;
      const urlDupError = validateUrlUniqueness(url);
      if (urlDupError) return urlDupError;

      // The name is optional for remote servers; when given it follows the
      // same rules as a STDIO name.
      const name = formData.get("name")?.toString().trim() || "";
      if (name) {
        const nameError = validateName(name);
        if (nameError) return nameError;
        const nameDupError = validateNameUniqueness(name);
        if (nameDupError) return nameDupError;
      }

      if (serverType === "shttp") {
        const timeoutStr = formData.get("timeout")?.toString() || "";
        const timeoutError = validateTimeout(timeoutStr);
        if (timeoutError) return timeoutError;
      }

      if (authMode === "header") {
        return validateHeaders(formData.get("headers")?.toString() || "");
      }

      return null;
    }

    if (serverType === "stdio") {
      return validateStdioServer(formData);
    }

    return null;
  };

  /** What the chosen authentication method saves for a remote server. */
  const buildCredential = (
    formData: FormData,
  ): Pick<MCPServerConfig, "api_key" | "auth"> => {
    const field = (name: string) => formData.get(name)?.toString().trim() || "";

    if (authMode === "bearer") {
      const apiKey = field("api_key");
      return apiKey ? { api_key: apiKey } : {};
    }
    if (authMode === "header") {
      return {
        auth: {
          strategy: "header",
          headers: parseHeaders(field("headers")),
        },
      };
    }
    if (authMode === "oauth2") {
      const scopes = field("oauth_scopes")
        .split(/[\s,]+/)
        .filter(Boolean);
      return {
        auth: {
          strategy: "oauth2",
          // An empty field is sent as null: a save keeps every stored
          // setting it leaves out.
          authentication: {
            type: "oauth",
            client_id: field("oauth_client_id") || null,
            client_secret: field("oauth_client_secret") || null,
            scopes: scopes.length > 0 ? scopes : null,
          },
        },
      };
    }
    // "None" on a server that has a credential removes it.
    return initialAuthMode === "none" ? {} : { auth: { strategy: "none" } };
  };

  const buildConfig = (formData: FormData): MCPServerConfig => {
    const baseConfig = {
      id: server?.id || `${serverType}-${Date.now()}`,
      type: serverType,
    };

    if (serverType === "sse" || serverType === "shttp") {
      const name = formData.get("name")?.toString().trim();
      const url = formData.get("url")?.toString().trim();
      const timeoutStr = formData.get("timeout")?.toString().trim();

      const serverConfig: MCPServerConfig = {
        ...baseConfig,
        ...(name && { name }),
        url: url!,
        ...buildCredential(formData),
      };

      if (serverType === "shttp" && timeoutStr) {
        const timeoutValue = parseInt(timeoutStr, 10);
        if (!Number.isNaN(timeoutValue)) {
          serverConfig.timeout = timeoutValue;
        }
      }

      return serverConfig;
    }

    const name = formData.get("name")?.toString().trim();
    const command = formData.get("command")?.toString().trim();
    const argsString = formData.get("args")?.toString().trim();
    const envString = formData.get("env")?.toString().trim();

    const args = argsString
      ? argsString
          .split("\n")
          .map((arg) => arg.trim())
          .filter(Boolean)
      : [];
    const env = parseEnvironmentVariables(envString || "");

    return {
      ...baseConfig,
      name: name!,
      command: command!,
      ...(args.length > 0 && { args }),
      ...(Object.keys(env).length > 0 && { env }),
    };
  };

  const handleSubmit = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setError(null);

    const formData = new FormData(event.currentTarget);
    const validationError = validateForm(formData);

    if (validationError) {
      setError(validationError);
      return;
    }

    onSubmit(buildConfig(formData));
  };

  const handleTestClick = () => {
    if (!onTest || !formRef.current) return;
    setError(null);
    const formData = new FormData(formRef.current);
    const validationError = validateForm(formData);
    if (validationError) {
      setError(validationError);
      return;
    }
    onTest(buildConfig(formData));
  };

  const isOAuth =
    (serverType === "sse" || serverType === "shttp") && authMode === "oauth2";
  // Only remote servers can be probed from the settings page; stdio servers
  // run inside the conversation sandbox. An OAuth server has no test either:
  // saving it runs the sign-in, which connects to it.
  const canTest =
    !!onTest && (serverType === "sse" || serverType === "shttp") && !isOAuth;
  // A failed sign-in is about OAuth, so another method does not show it.
  const message: TestMessage | null =
    isOAuth && signInError ? { ok: false, text: signInError } : testMessage;

  const formTestId =
    mode === "add" ? "add-mcp-server-form" : "edit-mcp-server-form";

  return (
    <form
      ref={formRef}
      data-testid={formTestId}
      onSubmit={handleSubmit}
      className="flex w-full flex-col items-stretch gap-6"
    >
      {mode === "add" && (
        <SettingsDropdownInput
          testId="server-type-dropdown"
          name="server-type"
          label={t(I18nKey.SETTINGS$MCP_SERVER_TYPE)}
          items={serverTypeOptions}
          selectedKey={serverType}
          onSelectionChange={(key) => setServerType(key as MCPServerType)}
          onInputChange={() => {}}
          isClearable={false}
          allowsCustomValue={false}
          required
          wrapperClassName="w-full"
        />
      )}

      {error && <p className="text-red-500 text-sm">{error}</p>}

      <SettingsInput
        testId="name-input"
        name="name"
        type="text"
        label={t(I18nKey.SETTINGS$MCP_NAME)}
        className="w-full"
        required={serverType === "stdio"}
        showOptionalTag={serverType !== "stdio"}
        defaultValue={server?.name || ""}
        placeholder="my-mcp-server"
        pattern="^[a-zA-Z0-9_-]+$"
      />

      {(serverType === "sse" || serverType === "shttp") && (
        <>
          <SettingsInput
            testId="url-input"
            name="url"
            type="url"
            label={t(I18nKey.SETTINGS$MCP_URL)}
            className="w-full"
            required
            defaultValue={server?.url || ""}
            placeholder="https://api.example.com"
          />

          <SettingsDropdownInput
            testId="auth-mode-dropdown"
            name="auth-mode"
            label={t(I18nKey.SETTINGS$MCP_ORG_AUTH)}
            items={authModeOptions}
            selectedKey={authMode}
            onSelectionChange={(key) => {
              if (!key) return;
              setAuthMode(key as RemoteAuthMode);
              // An error about the previous method's fields no longer applies.
              setError(null);
            }}
            onInputChange={() => {}}
            isClearable={false}
            allowsCustomValue={false}
            required
            wrapperClassName="w-full"
          />

          {authMode === "bearer" && (
            <SettingsInput
              testId="api-key-input"
              name="api_key"
              type="password"
              label={t(I18nKey.SETTINGS$MCP_API_KEY)}
              className="w-full"
              required
              defaultValue={
                initialAuthMode === "bearer" ? server?.api_key || "" : ""
              }
            />
          )}

          {authMode === "header" && (
            <label className="flex w-full flex-col gap-2.5">
              <span className="text-sm">{t(I18nKey.SETTINGS$MCP_HEADERS)}</span>
              <textarea
                data-testid="headers-input"
                name="headers"
                rows={4}
                defaultValue={formatEnvironmentVariables(
                  storedHeaders ?? undefined,
                )}
                placeholder="X-API-Key=value"
                className={cn(
                  formControlMultilineFieldClassName,
                  "resize-none",
                  "disabled:bg-[var(--oh-surface-raised)] disabled:border-[var(--oh-border-subtle)]",
                )}
              />
            </label>
          )}

          {authMode === "oauth2" && (
            <>
              <SettingsInput
                testId="oauth-client-id-input"
                name="oauth_client_id"
                type="text"
                label={t(I18nKey.SETTINGS$MCP_ORG_OAUTH_CLIENT_ID)}
                className="w-full"
                showOptionalTag
                defaultValue={storedOAuthField("client_id")}
                description={
                  <p className="text-xs text-tertiary-alt">
                    {t(I18nKey.SETTINGS$MCP_ORG_OAUTH_CLIENT_HELP)}
                  </p>
                }
              />
              <SettingsInput
                testId="oauth-client-secret-input"
                name="oauth_client_secret"
                type="password"
                label={t(I18nKey.SETTINGS$MCP_ORG_OAUTH_CLIENT_SECRET)}
                className="w-full"
                showOptionalTag
                defaultValue={storedOAuthField("client_secret")}
              />
              <SettingsInput
                testId="oauth-scopes-input"
                name="oauth_scopes"
                type="text"
                label={t(I18nKey.SETTINGS$MCP_ORG_OAUTH_SCOPES)}
                className="w-full"
                showOptionalTag
                defaultValue={storedOAuthField("scopes")}
                placeholder="read write"
                description={
                  <p className="text-xs text-tertiary-alt">
                    {t(I18nKey.SETTINGS$MCP_ORG_OAUTH_SCOPES_HELP)}
                  </p>
                }
              />
            </>
          )}

          {serverType === "shttp" && (
            <SettingsInput
              testId="timeout-input"
              name="timeout"
              type="number"
              label={t(I18nKey.SETTINGS$MCP_TIMEOUT_LABEL)}
              className="w-full"
              showOptionalTag
              defaultValue={server?.timeout?.toString() || ""}
              placeholder="60"
              min={1}
              max={3600}
            />
          )}
        </>
      )}

      {serverType === "stdio" && (
        <>
          <SettingsInput
            testId="command-input"
            name="command"
            type="text"
            label={t(I18nKey.SETTINGS$MCP_COMMAND)}
            className="w-full"
            required
            defaultValue={server?.command || ""}
            placeholder="npx"
          />

          <label className="flex w-full flex-col gap-2.5">
            <div className="flex items-center gap-2">
              <span className="text-sm">
                {t(I18nKey.SETTINGS$MCP_COMMAND_ARGUMENTS)}
              </span>
              <OptionalTag />
            </div>
            <textarea
              data-testid="args-input"
              name="args"
              rows={3}
              defaultValue={server?.args?.join("\n") || ""}
              placeholder="arg1&#10;arg2&#10;arg3"
              className={cn(
                formControlMultilineFieldClassName,
                "resize-none",
                "disabled:bg-[var(--oh-surface-raised)] disabled:border-[var(--oh-border-subtle)]",
              )}
            />
            <p className="text-xs text-tertiary-alt">
              {t(I18nKey.SETTINGS$MCP_COMMAND_ARGUMENTS_HELP)}
            </p>
          </label>

          <label className="flex w-full flex-col gap-2.5">
            <div className="flex items-center gap-2">
              <span className="text-sm">
                {t(I18nKey.SETTINGS$MCP_ENVIRONMENT_VARIABLES)}
              </span>
              <OptionalTag />
            </div>
            <textarea
              data-testid="env-input"
              name="env"
              rows={4}
              defaultValue={formatEnvironmentVariables(server?.env)}
              placeholder="KEY1=value1&#10;KEY2=value2"
              className={cn(
                formControlMultilineFieldClassName,
                "resize-none",
                "disabled:bg-[var(--oh-surface-raised)] disabled:border-[var(--oh-border-subtle)]",
              )}
            />
          </label>
        </>
      )}

      {message && (
        <p
          data-testid="mcp-test-message"
          className={cn(
            "text-sm whitespace-pre-wrap",
            message.ok ? "text-success" : "text-red-500",
          )}
        >
          {message.text}
        </p>
      )}

      <div className="flex w-full items-center justify-end gap-2">
        <BrandButton
          testId="cancel-button"
          type="button"
          variant="secondary"
          onClick={onCancel}
        >
          {t(I18nKey.BUTTON$CANCEL)}
        </BrandButton>
        {canTest && (
          <BrandButton
            testId="mcp-test-connection"
            type="button"
            variant="secondary"
            onClick={handleTestClick}
            isDisabled={isTestPending || isAuthorizing}
          >
            {isTestPending
              ? t(I18nKey.SETTINGS$MCP_TESTING)
              : t(I18nKey.SETTINGS$MCP_TEST_CONNECTION)}
          </BrandButton>
        )}
        <BrandButton
          testId="submit-button"
          type="submit"
          variant="primary"
          isDisabled={isTestPending || isAuthorizing}
        >
          {isAuthorizing && t(I18nKey.SETTINGS$MCP_ORG_OAUTH_AUTHORIZING)}
          {!isAuthorizing &&
            mode === "add" &&
            t(I18nKey.SETTINGS$MCP_ADD_SERVER)}
          {!isAuthorizing &&
            mode === "edit" &&
            t(I18nKey.SETTINGS$MCP_SAVE_SERVER)}
        </BrandButton>
      </div>
    </form>
  );
}
