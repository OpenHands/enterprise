import { FormEvent, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { BrandButton } from "#/components/features/settings/brand-button";
import { ConfirmationModal } from "#/components/shared/modals/confirmation-modal";
import {
  useDeleteServiceAccountGitConnection,
  usePutServiceAccountGitConnection,
} from "#/hooks/mutation/use-service-account-git-connection-mutations";
import { useServiceAccountGitConnection } from "#/hooks/query/use-service-account-git-connection";
import { I18nKey } from "#/i18n/declaration";

interface ServiceAccountGitConnectionProps {
  serviceAccountId: string;
}

type Provider = "github" | "bitbucket_data_center";

const inputClassName =
  "w-full rounded border border-[#4A4A4A] bg-[#222222] px-3 py-2 text-sm text-white placeholder:text-[#8A8A8A] focus:border-white focus:outline-none";

export function ServiceAccountGitConnection({
  serviceAccountId,
}: ServiceAccountGitConnectionProps) {
  const { t } = useTranslation();
  const { data: connection, isLoading } =
    useServiceAccountGitConnection(serviceAccountId);
  const putConnection = usePutServiceAccountGitConnection(serviceAccountId);
  const deleteConnection =
    useDeleteServiceAccountGitConnection(serviceAccountId);
  const [editing, setEditing] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [provider, setProvider] = useState<Provider>("github");
  const [host, setHost] = useState("");
  // Kept apart from the Bitbucket host so switching providers never carries a
  // Bitbucket server over as a GitHub tenant. Empty means github.com.
  const [githubHost, setGithubHost] = useState("");
  const [token, setToken] = useState("");
  const [appId, setAppId] = useState("");
  const [installationId, setInstallationId] = useState("");
  const [privateKey, setPrivateKey] = useState("");
  const deleteInFlight = useRef(false);

  useEffect(() => {
    if (!connection || editing) return;
    setProvider(connection.provider);
    if (connection.provider === "github") {
      setGithubHost(connection.host ?? "");
      setHost("");
    } else {
      setHost(connection.host ?? "");
      setGithubHost("");
    }
    setAppId(connection.github_app_id?.toString() ?? "");
    setInstallationId(connection.github_installation_id?.toString() ?? "");
  }, [connection, editing]);

  const resetSecretFields = () => {
    setToken("");
    setPrivateKey("");
  };

  const closeEditor = () => {
    setEditing(false);
    resetSecretFields();
  };

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const body =
      provider === "github"
        ? {
            provider,
            app_id: Number(appId),
            installation_id: Number(installationId),
            private_key: privateKey,
            ...(githubHost.trim() ? { host: githubHost.trim() } : {}),
          }
        : { provider, host, token };
    putConnection.mutate(body, { onSuccess: closeEditor });
  };

  const disconnect = () => {
    if (deleteInFlight.current) return;
    deleteInFlight.current = true;
    deleteConnection.mutate(undefined, {
      onSettled: () => {
        deleteInFlight.current = false;
        setConfirmDelete(false);
      },
    });
  };

  if (isLoading) return null;

  return (
    <section className="flex flex-col gap-2">
      <div className="flex items-start justify-between gap-4">
        <div className="min-w-0">
          <h4 className="text-sm font-medium">
            {t(I18nKey.SERVICE_ACCOUNTS$GIT_CONNECTION_HEADER)}
          </h4>
          <p className="mt-1 text-xs text-[#A3A3A3]">
            {t(I18nKey.SERVICE_ACCOUNTS$GIT_CONNECTION_HELP)}
          </p>
        </div>
        {!editing && (
          <BrandButton
            testId="service-account-git-connect-button"
            type="button"
            variant="secondary"
            onClick={() => setEditing(true)}
          >
            {connection ? t(I18nKey.BUTTON$EDIT) : t(I18nKey.BUTTON$CONNECT)}
          </BrandButton>
        )}
      </div>

      {!editing && connection && (
        <div className="mt-4 flex items-center justify-between rounded border border-[#3A3A3A] bg-[#242424] p-3 text-sm text-white">
          <div>
            <div className="font-medium">
              {connection.provider === "github"
                ? t(I18nKey.SERVICE_ACCOUNTS$GIT_PROVIDER_GITHUB_APP)
                : t(I18nKey.SERVICE_ACCOUNTS$GIT_PROVIDER_BITBUCKET_DC)}
            </div>
            <div className="mt-1 text-xs text-[#A3A3A3]">
              {connection.provider === "github"
                ? `${connection.host ?? "github.com"} · ${t(I18nKey.SERVICE_ACCOUNTS$GIT_APP_ID)} ${connection.github_app_id} · ${t(I18nKey.SERVICE_ACCOUNTS$GIT_INSTALLATION_ID)} ${connection.github_installation_id}`
                : connection.host}
            </div>
          </div>
          <BrandButton
            testId="service-account-git-disconnect-button"
            type="button"
            variant="secondary"
            onClick={() => setConfirmDelete(true)}
          >
            {t(I18nKey.BUTTON$DISCONNECT)}
          </BrandButton>
        </div>
      )}

      {!editing && !connection && (
        <p
          data-testid="service-account-git-empty"
          className="mt-3 text-sm text-[#A3A3A3]"
        >
          {t(I18nKey.SERVICE_ACCOUNTS$GIT_CONNECTION_EMPTY)}
        </p>
      )}

      {editing && (
        <form onSubmit={submit} className="mt-4 space-y-3">
          <label className="block text-sm text-white">
            <span className="mb-1 block">
              {t(I18nKey.SERVICE_ACCOUNTS$GIT_PROVIDER)}
            </span>
            <select
              data-testid="service-account-git-provider"
              value={provider}
              onChange={(event) => setProvider(event.target.value as Provider)}
              className={inputClassName}
            >
              <option value="github">
                {t(I18nKey.SERVICE_ACCOUNTS$GIT_PROVIDER_GITHUB_APP)}
              </option>
              <option value="bitbucket_data_center">
                {t(I18nKey.SERVICE_ACCOUNTS$GIT_PROVIDER_BITBUCKET_DC)}
              </option>
            </select>
          </label>

          {provider === "github" ? (
            <>
              <label className="block text-sm text-white">
                <span className="mb-1 block">
                  {t(I18nKey.SERVICE_ACCOUNTS$GIT_GITHUB_HOST)}
                </span>
                <input
                  data-testid="service-account-git-github-host"
                  value={githubHost}
                  onChange={(event) => setGithubHost(event.target.value)}
                  placeholder="github.com"
                  className={inputClassName}
                  autoComplete="off"
                  autoCorrect="off"
                  autoCapitalize="off"
                  spellCheck={false}
                />
                <span className="mt-1 block text-xs text-[#A3A3A3]">
                  {t(I18nKey.SERVICE_ACCOUNTS$GIT_GITHUB_HOST_HELP)}
                </span>
              </label>
              <label className="block text-sm text-white">
                <span className="mb-1 block">
                  {t(I18nKey.SERVICE_ACCOUNTS$GIT_APP_ID)}
                </span>
                <input
                  type="number"
                  min="1"
                  required
                  data-testid="service-account-git-app-id"
                  value={appId}
                  onChange={(event) => setAppId(event.target.value)}
                  className={inputClassName}
                />
              </label>
              <label className="block text-sm text-white">
                <span className="mb-1 block">
                  {t(I18nKey.SERVICE_ACCOUNTS$GIT_INSTALLATION_ID)}
                </span>
                <input
                  type="number"
                  min="1"
                  required
                  data-testid="service-account-git-installation-id"
                  value={installationId}
                  onChange={(event) => setInstallationId(event.target.value)}
                  className={inputClassName}
                />
              </label>
              <label className="block text-sm text-white">
                <span className="mb-1 block">
                  {t(I18nKey.SERVICE_ACCOUNTS$GIT_PRIVATE_KEY)}
                </span>
                <textarea
                  required
                  rows={5}
                  data-testid="service-account-git-private-key"
                  value={privateKey}
                  onChange={(event) => setPrivateKey(event.target.value)}
                  className={inputClassName}
                  autoComplete="off"
                  autoCorrect="off"
                  autoCapitalize="off"
                  spellCheck={false}
                />
              </label>
            </>
          ) : (
            <>
              <label className="block text-sm text-white">
                <span className="mb-1 block">
                  {t(I18nKey.SERVICE_ACCOUNTS$GIT_HOST)}
                </span>
                <input
                  data-testid="service-account-git-host"
                  required
                  value={host}
                  onChange={(event) => setHost(event.target.value)}
                  placeholder="bitbucket.example.com"
                  className={inputClassName}
                />
              </label>
              <label className="block text-sm text-white">
                <span className="mb-1 block">
                  {t(I18nKey.SERVICE_ACCOUNTS$GIT_TOKEN)}
                </span>
                <input
                  data-testid="service-account-git-token"
                  type="password"
                  required
                  value={token}
                  onChange={(event) => setToken(event.target.value)}
                  className={inputClassName}
                  autoComplete="new-password"
                  spellCheck={false}
                />
              </label>
            </>
          )}

          <div className="flex justify-end gap-2">
            <BrandButton
              type="button"
              variant="secondary"
              onClick={closeEditor}
            >
              {t(I18nKey.BUTTON$CANCEL)}
            </BrandButton>
            <BrandButton
              testId="service-account-git-submit-button"
              type="submit"
              variant="primary"
              isDisabled={putConnection.isPending}
            >
              {t(I18nKey.BUTTON$SAVE)}
            </BrandButton>
          </div>
        </form>
      )}

      {confirmDelete && (
        <ConfirmationModal
          text={t(I18nKey.SERVICE_ACCOUNTS$GIT_DISCONNECT_WARNING)}
          onConfirm={disconnect}
          onCancel={() => setConfirmDelete(false)}
        />
      )}
    </section>
  );
}
