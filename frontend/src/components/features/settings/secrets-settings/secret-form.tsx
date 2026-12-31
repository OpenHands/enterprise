import { useQueryClient } from "@tanstack/react-query";
import React from "react";
import { useTranslation } from "react-i18next";
import { I18nKey } from "#/i18n/declaration";
import { useCreateSecret } from "#/hooks/mutation/use-create-secret";
import { useUpdateSecret } from "#/hooks/mutation/use-update-secret";
import { SettingsInput } from "../settings-input";
import { cn } from "#/utils/utils";
import {
  formControlMultilineFieldClassName,
  formControlSettingsFieldClassName,
} from "#/utils/form-control-classes";
import { BrandButton } from "../brand-button";
import {
  ORG_SECRETS_QUERY_KEY,
  useSearchSecrets,
} from "#/hooks/query/use-get-secrets";
import { OptionalTag } from "../optional-tag";
import { useSelectedOrganizationId } from "#/context/use-selected-organization";
import { usePermission } from "#/hooks/organizations/use-permissions";
import { useSecretProxyAvailability } from "#/hooks/query/use-secret-proxy-availability";
import { SecretDeliverySettings } from "#/api/secrets-service.types";
import {
  isSecretNameValid,
  SECRET_NAME_PATTERN_SOURCE,
} from "#/utils/secret-name-validation";

const PROXY_HOSTS_EXAMPLE = "api.example.com, *.example.org";

/** "a.com, b.com" (or one per line) as a list of hosts. */
const parseProxyHosts = (input: string) =>
  input
    .split(/[\s,]+/)
    .map((host) => host.trim())
    .filter(Boolean);

interface SecretFormProps {
  mode: "add" | "edit";
  selectedSecret: string | null;
  /** Whether the secret being edited is org-shared. Org-shared secrets are
   * listed from the org endpoint, which the search results may not contain,
   * so the caller passes this rather than relying on the lookup below. */
  isSharedSecret?: boolean;
  /** Description of the secret being edited, from the row that opened the
   * form. */
  initialDescription?: string;
  /** Approved hosts of the secret being edited when it is delivered through
   * the secret proxy, from the row that opened the form. */
  initialProxyHosts?: string[];
  /** Name to prefill when adding, e.g. the secret an organization MCP
   * server asks each member to create (OHE-3091). */
  initialName?: string;
  /** Keep the prefilled name as is. The secret is then always personal:
   * it stands in for this member's own identity. */
  lockName?: boolean;
  onCancel: () => void;
}

export function SecretForm({
  mode,
  selectedSecret,
  isSharedSecret,
  initialDescription,
  initialProxyHosts,
  initialName,
  lockName = false,
  onCancel,
}: SecretFormProps) {
  const queryClient = useQueryClient();
  const { t } = useTranslation();
  const { organizationId } = useSelectedOrganizationId();
  const { hasPermission } = usePermission();
  const canShareWithOrg = hasPermission("manage_org_secrets") && !lockName;
  // Offered only where the selected organization is eligible for the beta.
  // Otherwise the form sends no delivery, which keeps a stored one.
  const secretProxyEnabled = useSecretProxyAvailability();
  // A proxy secret is never switched back to direct delivery (the server
  // answers 409): delete it and create a new secret instead.
  const isStoredProxySecret = mode === "edit" && !!initialProxyHosts?.length;

  const { data: secrets } = useSearchSecrets();
  const { mutate: createSecret } = useCreateSecret();
  const { mutate: updateSecret } = useUpdateSecret();

  const [error, setError] = React.useState<string | null>(null);
  const [isProxyDelivery, setIsProxyDelivery] = React.useState(
    !!initialProxyHosts?.length,
  );
  const [name, setName] = React.useState(
    mode === "edit" && selectedSecret ? selectedSecret : (initialName ?? ""),
  );
  const nameRuleId = React.useId();
  const secretNameRule = t(I18nKey.SETTINGS$SECRET_NAME_PATTERN_TITLE);
  // A locked prefill comes from the org MCP listing, whose own rule allows a
  // leading underscore: validate only names the user can edit.
  const isNameInvalid = !lockName && name !== "" && !isSecretNameValid(name);

  const selectedSecretObj =
    mode === "edit" && selectedSecret
      ? secrets?.find((secret) => secret.name === selectedSecret)
      : undefined;
  const selectedSecretIsShared =
    mode === "edit" &&
    (isSharedSecret ?? selectedSecretObj?.scope === "organization");

  const secretDescription =
    mode === "edit"
      ? (initialDescription ?? selectedSecretObj?.description)?.trim() || ""
      : "";

  const invalidateSecrets = () => {
    // Invalidate both the new infinite query and the legacy query for compatibility
    queryClient.invalidateQueries({
      queryKey: ["secrets-search"],
    });
    queryClient.invalidateQueries({
      queryKey: ["secrets", organizationId],
    });
    queryClient.invalidateQueries({
      queryKey: [ORG_SECRETS_QUERY_KEY],
    });
  };

  const handleCreateSecret = (
    name: string,
    value: string,
    description: string | undefined,
    isShared: boolean,
    delivery: SecretDeliverySettings | undefined,
  ) => {
    createSecret(
      {
        name,
        value,
        description,
        delivery,
        isShared,
        organizationId,
      },
      {
        onSettled: onCancel,
        onSuccess: invalidateSecrets,
      },
    );
  };

  const handleEditSecret = (
    secretToEdit: string,
    name: string,
    value: string | undefined,
    description: string | undefined,
    isShared: boolean,
    delivery: SecretDeliverySettings | undefined,
  ) => {
    updateSecret(
      {
        secretToEdit,
        name,
        value,
        description,
        delivery,
        isShared,
        organizationId,
      },
      {
        onSettled: onCancel,
        onSuccess: invalidateSecrets,
        // A failed value write can follow a rename that already went through.
        onError: invalidateSecrets,
      },
    );
  };

  const handleSubmit = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();

    const formData = new FormData(event.currentTarget);
    const name = formData.get("secret-name")?.toString();
    const value = formData.get("secret-value")?.toString().trim();
    const description = formData.get("secret-description")?.toString();
    const isShared =
      formData.get("secret-shared")?.toString() === "on" ||
      formData.get("secret-shared") === "on";

    if (name) {
      setError(null);

      if (!lockName && !isSecretNameValid(name)) {
        return;
      }

      const isNameAlreadyUsed = secrets?.some(
        (secret) => secret.name === name && secret.name !== selectedSecret,
      );
      if (isNameAlreadyUsed) {
        setError(t("SECRETS$SECRET_ALREADY_EXISTS"));
        return;
      }

      // Without the secret proxy the form sends no delivery, which leaves a
      // stored one untouched.
      let delivery: SecretDeliverySettings | undefined;
      if (secretProxyEnabled) {
        const proxyHosts = isProxyDelivery
          ? parseProxyHosts(
              formData.get("secret-proxy-hosts")?.toString() ?? "",
            )
          : [];
        if (isProxyDelivery && proxyHosts.length === 0) {
          setError(t(I18nKey.SECRETS$PROXY_HOSTS_REQUIRED));
          return;
        }
        delivery = {
          delivery: isProxyDelivery ? "proxy" : "direct",
          proxy_hosts: proxyHosts,
        };
      }

      if (mode === "add") {
        if (!value) {
          setError(t("SECRETS$SECRET_VALUE_REQUIRED"));
          return;
        }

        handleCreateSecret(
          name,
          value,
          description || undefined,
          isShared,
          delivery,
        );
      } else if (mode === "edit" && selectedSecret) {
        // A blank value keeps the stored one.
        handleEditSecret(
          selectedSecret,
          name,
          value || undefined,
          description || undefined,
          isShared,
          delivery,
        );
      }
    }
  };

  const formTestId = mode === "add" ? "add-secret-form" : "edit-secret-form";

  return (
    <form
      data-testid={formTestId}
      onSubmit={handleSubmit}
      className="flex flex-col items-start gap-6"
    >
      <SettingsInput
        testId="name-input"
        name="secret-name"
        type="text"
        label="Name"
        className="w-full max-w-[350px]"
        required
        value={name}
        onChange={setName}
        placeholder={t("SECRETS$API_KEY_EXAMPLE")}
        pattern={lockName ? undefined : SECRET_NAME_PATTERN_SOURCE}
        title={lockName ? undefined : secretNameRule}
        ariaDescribedBy={lockName ? undefined : nameRuleId}
        ariaInvalid={isNameInvalid}
        inputClassName={isNameInvalid ? "border-danger" : undefined}
        isReadOnly={lockName}
      />
      {!lockName && (
        <p
          id={nameRuleId}
          data-testid="name-input-rule"
          className={cn(
            "text-xs -mt-4",
            isNameInvalid ? "text-danger" : "text-muted",
          )}
        >
          {secretNameRule}
        </p>
      )}
      {error && <p className="text-red-500 text-sm">{error}</p>}

      <label className="flex flex-col gap-2.5 w-full max-w-[680px]">
        <span className="text-sm">
          {mode === "add"
            ? t(I18nKey.FORM$VALUE)
            : t(I18nKey.SECRETS$SECRET_VALUE_LEAVE_BLANK)}
        </span>
        <textarea
          data-testid="value-input"
          name="secret-value"
          required={mode === "add"}
          className={cn(
            formControlMultilineFieldClassName,
            "resize-none",
            "disabled:bg-[var(--oh-surface-raised)] disabled:border-[var(--oh-border-subtle)]",
          )}
          rows={8}
        />
      </label>

      <label className="flex flex-col gap-2.5 w-full max-w-[680px]">
        <div className="flex items-center gap-2">
          <span className="text-sm">{t(I18nKey.FORM$DESCRIPTION)}</span>
          <OptionalTag />
        </div>
        <input
          data-testid="description-input"
          name="secret-description"
          defaultValue={secretDescription}
          className={cn(
            formControlSettingsFieldClassName,
            "disabled:bg-[var(--oh-surface-raised)] disabled:border-[var(--oh-border-subtle)]",
          )}
        />
      </label>

      {canShareWithOrg && (
        <div
          data-testid="share-with-org-label"
          className="flex items-start gap-2.5 w-full max-w-[680px]"
        >
          <input
            id="secret-shared"
            data-testid="share-with-org-checkbox"
            name="secret-shared"
            type="checkbox"
            defaultChecked={selectedSecretIsShared}
            className="mt-0.5 size-4 cursor-pointer accent-[var(--oh-brand)]"
          />
          <label
            htmlFor="secret-shared"
            className="flex flex-1 flex-col gap-1 cursor-pointer"
          >
            <span className="text-sm">
              {t(I18nKey.SECRETS$SHARE_WITH_ORGANIZATION)}
            </span>
            <span className="text-xs text-muted">
              {t(I18nKey.SECRETS$SHARE_WITH_ORGANIZATION_DESCRIPTION)}
            </span>
          </label>
        </div>
      )}

      {secretProxyEnabled && (
        <div
          data-testid="proxy-delivery-label"
          className="flex items-start gap-2.5 w-full max-w-[680px]"
        >
          <input
            id="secret-proxy-delivery"
            data-testid="proxy-delivery-checkbox"
            type="checkbox"
            checked={isProxyDelivery}
            disabled={isStoredProxySecret}
            onChange={(event) => setIsProxyDelivery(event.target.checked)}
            className="mt-0.5 size-4 cursor-pointer accent-[var(--oh-brand)] disabled:cursor-not-allowed"
          />
          <label
            htmlFor="secret-proxy-delivery"
            className="flex flex-1 flex-col gap-1 cursor-pointer"
          >
            <span className="text-sm">{t(I18nKey.SECRETS$PROXY_DELIVERY)}</span>
            <span className="text-xs text-muted">
              {t(I18nKey.SECRETS$PROXY_DELIVERY_DESCRIPTION)}
            </span>
          </label>
        </div>
      )}

      {secretProxyEnabled && isProxyDelivery && (
        <label className="flex flex-col gap-2.5 w-full max-w-[680px]">
          <span className="text-sm">{t(I18nKey.SECRETS$PROXY_HOSTS)}</span>
          <input
            data-testid="proxy-hosts-input"
            name="secret-proxy-hosts"
            defaultValue={initialProxyHosts?.join(", ") ?? ""}
            placeholder={PROXY_HOSTS_EXAMPLE}
            className={formControlSettingsFieldClassName}
          />
          <span className="text-xs text-muted">
            {t(I18nKey.SECRETS$PROXY_HOSTS_DESCRIPTION)}
          </span>
        </label>
      )}

      <div className="flex items-center gap-4">
        <BrandButton
          testId="cancel-button"
          type="button"
          variant="secondary"
          onClick={onCancel}
        >
          {t(I18nKey.BUTTON$CANCEL)}
        </BrandButton>
        <BrandButton
          testId="submit-button"
          type="submit"
          variant="primary"
          isDisabled={isNameInvalid}
        >
          {mode === "add" && t("SECRETS$ADD_SECRET")}
          {mode === "edit" && t("SECRETS$EDIT_SECRET")}
        </BrandButton>
      </div>
    </form>
  );
}
