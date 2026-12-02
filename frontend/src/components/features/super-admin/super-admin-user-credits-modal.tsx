import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { OrgModal } from "#/components/shared/modals/org-modal";
import { SettingsInput } from "#/components/features/settings/settings-input";
import { SettingsTextarea } from "#/components/features/settings/settings-textarea";
import { useBumpSuperAdminUserCredits } from "#/hooks/mutation/use-super-admin-mutations";
import { useSuperAdminUserCredits } from "#/hooks/query/use-super-admin";
import { I18nKey } from "#/i18n/declaration";
import type { SuperAdminUserRow } from "./super-admin-types";

interface SuperAdminUserCreditsModalProps {
  user: SuperAdminUserRow;
  onClose: () => void;
}

function formatCurrency(value: number | null | undefined) {
  if (value === null || value === undefined) {
    return "—";
  }
  return new Intl.NumberFormat(undefined, {
    style: "currency",
    currency: "USD",
    maximumFractionDigits: 2,
  }).format(value);
}

export function SuperAdminUserCreditsModal({
  user,
  onClose,
}: SuperAdminUserCreditsModalProps) {
  const { t } = useTranslation();
  const [amount, setAmount] = useState("");
  const [reason, setReason] = useState("");
  const credits = useSuperAdminUserCredits(user.id);
  const bumpCredits = useBumpSuperAdminUserCredits();

  const parsedAmount = Number(amount);
  const amountError = useMemo(() => {
    if (amount.trim() === "") {
      return null;
    }
    if (!Number.isFinite(parsedAmount) || parsedAmount <= 0) {
      return t(I18nKey.SUPER_ADMIN$USER_CREDITS_AMOUNT_ERROR);
    }
    return null;
  }, [amount, parsedAmount, t]);

  const isSubmitDisabled =
    amount.trim() === "" || amountError !== null || bumpCredits.isPending;

  return (
    <OrgModal
      testId="super-admin-user-credits-modal"
      title={t(I18nKey.SUPER_ADMIN$USER_CREDITS_BUMP_TITLE)}
      description={t(I18nKey.SUPER_ADMIN$USER_CREDITS_BUMP_DESCRIPTION, {
        name: user.email || user.name,
      })}
      primaryButtonText={t(I18nKey.SUPER_ADMIN$USER_CREDITS_BUMP_SUBMIT)}
      secondaryButtonText={t(I18nKey.BUTTON$CANCEL)}
      primaryButtonTestId="super-admin-user-credits-submit"
      secondaryButtonTestId="super-admin-user-credits-cancel"
      onClose={onClose}
      onPrimaryClick={() => {
        bumpCredits.mutate(
          {
            userId: user.id,
            budgetIncrement: parsedAmount,
            reason: reason.trim() || undefined,
          },
          { onSuccess: onClose },
        );
      }}
      isLoading={bumpCredits.isPending}
      isPrimaryDisabled={isSubmitDisabled}
      showCloseButton
    >
      <div className="flex w-full flex-col gap-4 text-sm">
        <div className="grid grid-cols-2 gap-3 rounded-lg border border-[var(--oh-border)] bg-surface-base p-3">
          <div>
            <p className="text-xs text-muted">
              {t(I18nKey.SUPER_ADMIN$USER_CREDITS_CURRENT_BUDGET)}
            </p>
            <p data-testid="super-admin-user-credits-current-budget">
              {credits.isLoading
                ? t(I18nKey.SUPER_ADMIN$LOADING)
                : formatCurrency(credits.data?.current_budget)}
            </p>
          </div>
          <div>
            <p className="text-xs text-muted">
              {t(I18nKey.SUPER_ADMIN$USER_CREDITS_CURRENT_SPEND)}
            </p>
            <p data-testid="super-admin-user-credits-current-spend">
              {credits.isLoading
                ? t(I18nKey.SUPER_ADMIN$LOADING)
                : formatCurrency(credits.data?.current_spend)}
            </p>
          </div>
          <div>
            <p className="text-xs text-muted">
              {t(I18nKey.SUPER_ADMIN$USER_CREDITS_BUMP_COUNT)}
            </p>
            <p data-testid="super-admin-user-credits-count">
              {credits.isLoading
                ? t(I18nKey.SUPER_ADMIN$LOADING)
                : (credits.data?.successful_bump_count ??
                  user.creditBumpCount ??
                  0)}
            </p>
          </div>
          <div>
            <p className="text-xs text-muted">
              {t(I18nKey.SUPER_ADMIN$USER_CREDITS_TEAM_ID)}
            </p>
            <p
              className="truncate"
              data-testid="super-admin-user-credits-team-id"
            >
              {credits.isLoading
                ? t(I18nKey.SUPER_ADMIN$LOADING)
                : credits.data?.team_id}
            </p>
          </div>
        </div>
        {credits.isError ? (
          <p className="text-sm text-red-400">
            {t(I18nKey.SUPER_ADMIN$USER_CREDITS_LOAD_ERROR)}
          </p>
        ) : null}
        <SettingsInput
          testId="super-admin-user-credits-amount"
          label={t(I18nKey.SUPER_ADMIN$USER_CREDITS_AMOUNT_LABEL)}
          type="number"
          min={0.01}
          step={0.01}
          value={amount}
          onChange={setAmount}
          error={amountError ?? undefined}
          isDisabled={credits.isLoading || bumpCredits.isPending}
          showRequiredTag
        />
        <SettingsTextarea
          testId="super-admin-user-credits-reason"
          label={t(I18nKey.SUPER_ADMIN$USER_CREDITS_REASON_LABEL)}
          value={reason}
          onChange={setReason}
          rows={3}
          showOptionalTag
          isDisabled={bumpCredits.isPending}
        />
      </div>
    </OrgModal>
  );
}
