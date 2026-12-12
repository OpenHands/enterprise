import React from "react";
import { AxiosError } from "axios";
import { useTranslation } from "react-i18next";
import { I18nKey } from "#/i18n/declaration";
import { ModalBackdrop } from "#/components/shared/modals/modal-backdrop";
import { toSdkMcpServer } from "#/hooks/mutation/use-install-mcp-server";
import type { MCPAuthCredential } from "#/types/settings";
import { makeMcpTestErrorMessage } from "#/utils/mcp-library";
import { authorizeMcpOAuth } from "#/utils/mcp-oauth-flow";
import { retrieveAxiosErrorMessage } from "#/utils/retrieve-axios-error-message";
import { MCPServerForm, type TestMessage } from "./mcp-server-form";

type MCPServerType = "sse" | "stdio" | "shttp";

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

interface MCPServerModalProps {
  mode: "add" | "edit";
  server?: MCPServerConfig;
  existingServers: MCPServerConfig[];
  reservedNames?: string[];
  onSubmit: (server: MCPServerConfig) => void;
  onClose: () => void;
  onTest?: (server: MCPServerConfig) => void;
  isTestPending?: boolean;
  testMessage?: TestMessage | null;
}

export function MCPServerModal({
  mode,
  server,
  existingServers,
  reservedNames,
  onSubmit,
  onClose,
  onTest,
  isTestPending,
  testMessage,
}: MCPServerModalProps) {
  const { t } = useTranslation();
  const [isAuthorizing, setIsAuthorizing] = React.useState(false);
  const [signInError, setSignInError] = React.useState<string | null>(null);
  // A sign-in can outlive the modal; its result is then dropped.
  const isOpen = React.useRef(true);
  React.useEffect(() => {
    isOpen.current = true;
    return () => {
      isOpen.current = false;
    };
  }, []);

  /**
   * An OAuth server is saved with the tokens its sign-in returns. The sign-in
   * window has to open inside the click, so nothing is awaited before
   * `authorizeMcpOAuth`.
   */
  const handleSubmit = async (config: MCPServerConfig) => {
    const { auth } = config;
    if (config.type === "stdio" || auth?.strategy !== "oauth2") {
      onSubmit(config);
      return;
    }

    setSignInError(null);
    setIsAuthorizing(true);
    try {
      // The stored name lets the backend restore an unchanged client secret
      // and reuse the server's tokens.
      const name = server?.name ?? config.name ?? config.type;
      const result = await authorizeMcpOAuth({
        name,
        server: toSdkMcpServer({
          type: config.type,
          name,
          url: config.url ?? "",
          auth,
        }),
      });
      if (!isOpen.current) return;
      if (!result.ok) {
        setSignInError(
          makeMcpTestErrorMessage(
            t,
            result.errorKind,
            result.error,
            config.type,
          ),
        );
        return;
      }
      // Without a state in the answer the save leaves `state` out, and the
      // backend keeps the tokens a stored server at this URL already has.
      onSubmit(
        result.oauthState
          ? { ...config, auth: { ...auth, state: result.oauthState } }
          : config,
      );
    } catch (error) {
      setSignInError(
        retrieveAxiosErrorMessage(error as AxiosError) ||
          t(I18nKey.ERROR$GENERIC),
      );
    } finally {
      setIsAuthorizing(false);
    }
  };

  return (
    <ModalBackdrop
      onClose={onClose}
      aria-label={
        mode === "add"
          ? t(I18nKey.SETTINGS$MCP_ADD_SERVER)
          : t(I18nKey.SETTINGS$MCP_EDIT_CONFIGURATION)
      }
    >
      <div
        data-testid={
          mode === "add" ? "add-mcp-server-modal" : "edit-mcp-server-modal"
        }
        className="flex max-h-[90vh] w-[560px] max-w-[90vw] flex-col gap-4 overflow-y-auto rounded-xl border border-[var(--oh-border)] bg-base-secondary p-6 custom-scrollbar"
      >
        <h3 className="text-xl font-bold">
          {mode === "add"
            ? t(I18nKey.SETTINGS$MCP_ADD_SERVER)
            : t(I18nKey.SETTINGS$MCP_EDIT_CONFIGURATION)}
        </h3>
        <MCPServerForm
          mode={mode}
          server={server}
          existingServers={existingServers}
          reservedNames={reservedNames}
          onSubmit={handleSubmit}
          onCancel={onClose}
          onTest={onTest}
          isTestPending={isTestPending}
          testMessage={testMessage}
          isAuthorizing={isAuthorizing}
          signInError={signInError}
        />
      </div>
    </ModalBackdrop>
  );
}
