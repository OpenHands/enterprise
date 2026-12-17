import { type FormEvent, useState } from "react";
import { useTranslation } from "react-i18next";
import type { ResolverLabel } from "#/api/super-admin-service/super-admin-service.api";
import { BrandButton } from "#/components/features/settings/brand-button";
import { SettingsInput } from "#/components/features/settings/settings-input";
import { useUpdateResolverLabel } from "#/hooks/mutation/use-super-admin-mutations";
import { useResolverLabel } from "#/hooks/query/use-super-admin";
import { I18nKey } from "#/i18n/declaration";

// The labels the API accepts: what every provider takes as an issue label and
// as a mention.
const VALID_LABEL = /^[A-Za-z0-9][A-Za-z0-9_-]{0,49}$/;

function ResolverLabelField({ saved }: { saved: ResolverLabel }) {
  const { t } = useTranslation();
  const { mutate: saveLabel, isPending } = useUpdateResolverLabel();
  const [draft, setDraft] = useState(saved.resolver_label);

  const label = draft.trim();
  const isValid = VALID_LABEL.test(label);
  const canSubmit = isValid && label !== saved.resolver_label;

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (canSubmit) {
      saveLabel(label);
    }
  };

  // Only the input is capped, so the label and hint stay on one line.
  return (
    <form
      onSubmit={handleSubmit}
      data-testid="instance-resolver-label"
      className="flex flex-col gap-4"
    >
      <SettingsInput
        testId="instance-resolver-label-input"
        name="resolverLabel"
        type="text"
        inputClassName="max-w-md"
        labelClassName="shrink-0"
        label={t(I18nKey.SUPER_ADMIN$INSTANCE_RESOLVER_LABEL)}
        hint={t(I18nKey.SUPER_ADMIN$INSTANCE_RESOLVER_LABEL_HINT)}
        value={draft}
        onChange={setDraft}
        error={
          isValid
            ? undefined
            : t(I18nKey.SUPER_ADMIN$INSTANCE_RESOLVER_LABEL_INVALID)
        }
        autoComplete="off"
      />
      {/* The deployment's label replaces the saved one at each start. */}
      {saved.env_resolver_label ? (
        <p
          data-testid="instance-resolver-label-env-notice"
          className="text-xs text-[var(--oh-muted)]"
        >
          {t(
            saved.env_resolver_label === saved.resolver_label
              ? I18nKey.SUPER_ADMIN$INSTANCE_RESOLVER_LABEL_FROM_ENV
              : I18nKey.SUPER_ADMIN$INSTANCE_RESOLVER_LABEL_ENV_RESET,
            { label: saved.env_resolver_label },
          )}
        </p>
      ) : null}
      <BrandButton
        testId="instance-resolver-label-submit"
        type="submit"
        variant="primary"
        className="self-start"
        isDisabled={!canSubmit || isPending}
      >
        {t(I18nKey.SETTINGS$SAVE_CHANGES)}
      </BrandButton>
    </form>
  );
}

/**
 * The issue label, and with "@" the mention, that starts OpenHands on issues
 * and pull requests. A saved label applies to new events with no restart.
 */
export function InstanceResolverLabelSetting() {
  const { data: saved } = useResolverLabel();

  // Remounted on save, so the field follows the saved label.
  return saved ? (
    <ResolverLabelField key={saved.resolver_label} saved={saved} />
  ) : null;
}
