import { redirect, useSearchParams } from "react-router";
import React from "react";
import { useTranslation } from "react-i18next";
import { PaymentForm } from "#/components/features/payment/payment-form";
import { TrainingLicenseSection } from "#/components/features/training-license/training-license-section";
import {
  displayErrorToast,
  displaySuccessToast,
} from "#/utils/custom-toast-handlers";
import { I18nKey } from "#/i18n/declaration";
import { useMe } from "#/hooks/query/use-me";
import { usePermission } from "#/hooks/organizations/use-permissions";
import { getActiveOrganizationUser } from "#/utils/org/permission-checks";
import { isBillingHidden } from "#/utils/org/billing-visibility";
import { queryClient } from "#/query-client-config";
import OptionService from "#/api/option-service/option-service.api";
import { WebClientConfig } from "#/api/option-service/option.types";
import { QUERY_KEYS, CONFIG_CACHE_OPTIONS } from "#/hooks/query/query-keys";
import { getFirstAvailablePath } from "#/utils/settings-utils";

const BILLING_LOADER_OK = {} as const;

export const clientLoader = async () => {
  let config: WebClientConfig | undefined;
  try {
    config = await queryClient.fetchQuery<WebClientConfig>({
      queryKey: QUERY_KEYS.WEB_CLIENT_CONFIG,
      queryFn: OptionService.getConfig,
      ...CONFIG_CACHE_OPTIONS,
    });
  } catch {
    return BILLING_LOADER_OK;
  }

  const isSaas = config?.app_mode === "saas";
  const featureFlags = config?.feature_flags;

  const getFallbackPath = () =>
    getFirstAvailablePath(isSaas, featureFlags) ?? "/settings";

  const user = await getActiveOrganizationUser();

  if (!user) {
    return redirect(getFallbackPath());
  }

  // `/me` permissions are what the backend enforces. Missing = none.
  if (
    isBillingHidden(config, user.permissions?.includes("view_billing") === true)
  ) {
    return redirect(getFallbackPath());
  }

  return BILLING_LOADER_OK;
};

function BillingSettingsScreen() {
  const { t } = useTranslation();
  const [searchParams, setSearchParams] = useSearchParams();
  const { data: me } = useMe();
  const { hasPermission } = usePermission();
  const canAddCredits = !!me && hasPermission("add_credits");
  const checkoutStatus = searchParams.get("checkout");
  const hasHandledCheckoutRef = React.useRef(false);

  React.useEffect(() => {
    if (!checkoutStatus) return;
    if (hasHandledCheckoutRef.current) return;
    hasHandledCheckoutRef.current = true;

    if (checkoutStatus === "success") {
      displaySuccessToast(t(I18nKey.PAYMENT$SUCCESS));
      setSearchParams({});
    } else if (checkoutStatus === "cancel") {
      displayErrorToast(t(I18nKey.PAYMENT$CANCELLED));
      setSearchParams({});
    }
  }, [checkoutStatus, setSearchParams, t]);

  return (
    <div className="flex flex-col gap-6">
      <PaymentForm isDisabled={!canAddCredits} />
      <TrainingLicenseSection className="w-full max-w-[680px]" />
    </div>
  );
}

export default BillingSettingsScreen;
