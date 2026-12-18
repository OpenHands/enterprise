import { useTranslation } from "react-i18next";
import {
  type ConfiguredLicense,
  type LicenseLimits,
} from "#/api/license-service/license-service.api";
import { BrandButton } from "#/components/features/settings/brand-button";
import { formatLicenseDate } from "#/components/features/settings/license-banner";
import { useRefreshLicense } from "#/hooks/mutation/use-refresh-license";
import { I18nKey } from "#/i18n/declaration";
import { cn } from "#/utils/utils";

const CAPABILITY_LABELS = {
  sso: I18nKey.LICENSE$FEATURE_SSO,
  worklogs: I18nKey.LICENSE$FEATURE_WORKLOGS,
  factory_dashboards: I18nKey.LICENSE$FEATURE_FACTORY_DASHBOARDS,
} as const;

const LIMIT_LABELS: Record<keyof LicenseLimits, I18nKey> = {
  users: I18nKey.LICENSE$LIMIT_USERS,
  orgs: I18nKey.LICENSE$LIMIT_ORGS,
  conversations: I18nKey.LICENSE$LIMIT_CONVERSATIONS,
  sandboxes: I18nKey.LICENSE$LIMIT_SANDBOXES,
};

function formatCheckTime(iso: string): string {
  return new Date(iso).toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

/**
 * The last license check with Customer Center, what the license grants, and a
 * button that checks again now. Capabilities that are off and limits that are
 * unlimited are left out.
 */
export function LicenseDetails({ license }: { license: ConfiguredLicense }) {
  const { t } = useTranslation();
  const { mutate: refresh, isPending } = useRefreshLicense();

  const capabilities = (
    Object.keys(CAPABILITY_LABELS) as (keyof typeof CAPABILITY_LABELS)[]
  ).filter((name) => license.features?.[name]);
  const limits = (Object.keys(LIMIT_LABELS) as (keyof LicenseLimits)[]).filter(
    (name) => license.limits?.[name] != null,
  );
  const offline = license.kind === "offline";

  return (
    <div className="flex flex-col gap-4" data-testid="license-details">
      <dl className="flex flex-col gap-1 text-sm">
        {offline ? null : (
          <div className="flex gap-2" data-testid="license-last-check">
            <dt className="text-[var(--oh-muted)]">
              {t(I18nKey.LICENSE$LAST_CHECKED)}
            </dt>
            <dd>
              {license.last_checked_at ? (
                <>
                  {formatCheckTime(license.last_checked_at)}{" "}
                  <span
                    data-testid="license-last-check-result"
                    className={cn(
                      license.last_check_succeeded
                        ? "text-green-400"
                        : "text-[var(--oh-danger)]",
                    )}
                  >
                    (
                    {t(
                      license.last_check_succeeded
                        ? I18nKey.LICENSE$CHECK_SUCCEEDED
                        : I18nKey.LICENSE$CHECK_FAILED,
                    )}
                    )
                  </span>
                </>
              ) : (
                t(I18nKey.LICENSE$NOT_CHECKED_YET)
              )}
            </dd>
          </div>
        )}
        {license.last_check_recorded === false ? (
          <p
            className="text-xs text-amber-200"
            data-testid="license-check-not-saved"
          >
            {t(I18nKey.LICENSE$CHECK_NOT_SAVED)}
          </p>
        ) : null}
        {license.features || license.limits ? (
          <div className="flex gap-2" data-testid="license-expiration">
            <dt className="text-[var(--oh-muted)]">
              {t(I18nKey.LICENSE$EXPIRES)}
            </dt>
            <dd>
              {license.license_ends_at
                ? formatLicenseDate(license.license_ends_at)
                : t(I18nKey.LICENSE$NEVER_EXPIRES)}
            </dd>
          </div>
        ) : null}
      </dl>
      {capabilities.length > 0 ? (
        <div className="flex flex-col gap-1" data-testid="license-capabilities">
          <h3 className="text-sm font-medium">
            {t(I18nKey.LICENSE$CAPABILITIES)}
          </h3>
          <ul className="list-inside list-disc text-sm">
            {capabilities.map((name) => (
              <li key={name}>{t(CAPABILITY_LABELS[name])}</li>
            ))}
          </ul>
        </div>
      ) : null}
      {limits.length > 0 ? (
        <div className="flex flex-col gap-1" data-testid="license-limits">
          <h3 className="text-sm font-medium">{t(I18nKey.LICENSE$LIMITS)}</h3>
          <ul className="list-inside list-disc text-sm">
            {limits.map((name) => (
              <li key={name} data-testid={`license-limit-${name}`}>
                {t(LIMIT_LABELS[name])}:{" "}
                {license.limits?.[name]?.toLocaleString()}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      {offline ? null : (
        <div>
          <BrandButton
            type="button"
            variant="secondary"
            testId="license-refresh"
            isDisabled={isPending}
            onClick={() => refresh()}
          >
            {t(I18nKey.LICENSE$REFRESH)}
          </BrandButton>
        </div>
      )}
    </div>
  );
}
