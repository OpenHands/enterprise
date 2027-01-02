import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { OrgModal } from "#/components/shared/modals/org-modal";
import { SettingsInput } from "#/components/features/settings/settings-input";
import { useCreateOrganization } from "#/hooks/mutation/use-create-organization";
import { useMe } from "#/hooks/query/use-me";
import { useOrganizations } from "#/hooks/query/use-organizations";
import { useSuperAdminUsers } from "#/hooks/query/use-super-admin";
import { useAppMode } from "#/hooks/use-app-mode";
import { useDebounce } from "#/hooks/use-debounce";
import { I18nKey } from "#/i18n/declaration";
import { Dropdown } from "#/ui/dropdown/dropdown";
import {
  displayErrorToast,
  displaySuccessToast,
} from "#/utils/custom-toast-handlers";

/** The owner list is searched on the server, so it only holds the best matches. */
const OWNER_OPTIONS_LIMIT = 20;

interface CreateOrganizationModalProps {
  contactEmail?: string;
  contactName?: string;
  onClose: () => void;
}

export function CreateOrganizationModal({
  contactEmail,
  contactName: contactNameProp,
  onClose,
}: CreateOrganizationModalProps) {
  const { t } = useTranslation();
  const { data } = useOrganizations();
  const { data: me } = useMe();
  // A self-hosted install does not route Git events by claim, so a second
  // organization does not stop them.
  const { isSelfHosted } = useAppMode();
  const [ownerSearch, setOwnerSearch] = useState("");
  const debouncedOwnerSearch = useDebounce(ownerSearch.trim(), 300);
  const { data: users } = useSuperAdminUsers({
    limit: OWNER_OPTIONS_LIMIT,
    q: debouncedOwnerSearch || undefined,
  });
  const { mutateAsync: createOrganization, isPending } =
    useCreateOrganization();
  const [name, setName] = useState("");
  const [contactName, setContactName] = useState(contactNameProp ?? "");
  const [email, setEmail] = useState(contactEmail ?? "");
  const [ownerUserId, setOwnerUserId] = useState<string>();

  // The caller owns the new organization unless they pick another user.
  const meOption = me
    ? {
        value: me.user_id,
        label: t(I18nKey.ORG$OWNER_ME, { email: me.email }),
      }
    : undefined;
  const ownerOptions = [
    ...(meOption ? [meOption] : []),
    // A pending invitation has no account to own an organization yet.
    ...(users?.items ?? []).flatMap((user) =>
      user.user_id && user.user_id !== me?.user_id
        ? [
            {
              value: user.user_id,
              label: user.email || user.name || user.user_id,
            },
          ]
        : [],
    ),
  ];

  const inferredContactName =
    contactNameProp?.trim() ||
    data?.organizations.find((org) => org.is_personal)?.contact_name?.trim() ||
    "";

  useEffect(() => {
    if (!inferredContactName) {
      return;
    }
    setContactName((current) => current || inferredContactName);
  }, [inferredContactName]);

  const handleSubmit = async () => {
    const trimmedName = name.trim();
    const trimmedContactName = contactName.trim();
    const trimmedEmail = email.trim();

    if (!trimmedName || !trimmedContactName || !trimmedEmail) {
      displayErrorToast(t(I18nKey.ORG$CREATE_ORGANIZATION_REQUIRED_FIELDS));
      return;
    }

    try {
      await createOrganization({
        name: trimmedName,
        contact_name: trimmedContactName,
        contact_email: trimmedEmail,
        owner_user_id: ownerUserId ?? me?.user_id,
      });
      displaySuccessToast(t(I18nKey.ORG$CREATE_ORGANIZATION_SUCCESS));
      onClose();
    } catch {
      displayErrorToast(t(I18nKey.ORG$CREATE_ORGANIZATION_ERROR));
    }
  };

  return (
    <OrgModal
      testId="create-organization-form"
      title={t(I18nKey.ORG$CREATE_ORGANIZATION)}
      description={t(I18nKey.ORG$CREATE_ORGANIZATION_DESCRIPTION)}
      primaryButtonText={t(I18nKey.ORG$CREATE_ORGANIZATION)}
      onPrimaryClick={handleSubmit}
      onClose={onClose}
      isLoading={isPending}
    >
      <div className="flex flex-col gap-3 w-full">
        {data?.defaultOrgFallbackActive && !isSelfHosted && (
          <div
            data-testid="create-organization-routing-warning"
            className="rounded-md border px-3 py-2 text-xs leading-5 bg-amber-500/15 text-amber-200 border-amber-500/40"
          >
            {t(I18nKey.ORG$CREATE_ORGANIZATION_ROUTING_WARNING)}
          </div>
        )}
        <SettingsInput
          testId="create-organization-name"
          type="text"
          label={t(I18nKey.ORG$ORGANIZATION_NAME)}
          value={name}
          placeholder={t(I18nKey.ORG$ORGANIZATION_NAME_PLACEHOLDER)}
          onChange={setName}
        />
        <label className="flex flex-col gap-2.5 w-full min-w-0">
          <span className="text-sm">{t(I18nKey.ORG$OWNER)}</span>
          <Dropdown
            key={meOption?.value}
            testId="create-organization-owner"
            options={ownerOptions}
            defaultValue={meOption}
            onSearchChange={setOwnerSearch}
            onChange={(option) => setOwnerUserId(option?.value)}
          />
        </label>
        <SettingsInput
          testId="create-organization-contact-name"
          type="text"
          label={t(I18nKey.ORG$CONTACT_NAME)}
          value={contactName}
          placeholder={t(I18nKey.ORG$CONTACT_NAME_PLACEHOLDER)}
          onChange={setContactName}
        />
        <SettingsInput
          testId="create-organization-contact-email"
          type="email"
          label={t(I18nKey.ORG$CONTACT_EMAIL)}
          value={email}
          placeholder={t(I18nKey.ORG$CONTACT_EMAIL_PLACEHOLDER)}
          onChange={setEmail}
        />
      </div>
    </OrgModal>
  );
}
