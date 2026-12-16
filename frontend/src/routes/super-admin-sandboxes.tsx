import { useTranslation } from "react-i18next";
import { NavLink, Outlet } from "react-router";
import { SUPER_ADMIN_PATHS } from "#/constants/super-admin-nav";
import { I18nKey } from "#/i18n/declaration";
import { cn } from "#/utils/utils";

const tabs = [
  {
    to: SUPER_ADMIN_PATHS.sandboxSpecs,
    label: I18nKey.SUPER_ADMIN$SANDBOXES_SPECS_TAB,
  },
  {
    to: SUPER_ADMIN_PATHS.sandboxQuotas,
    label: I18nKey.SUPER_ADMIN$SANDBOXES_QUOTAS_TAB,
  },
];

export default function SuperAdminSandboxes() {
  const { t } = useTranslation();

  return (
    <div className="flex flex-col gap-5">
      <nav
        aria-label={t(I18nKey.SUPER_ADMIN$POLICY_SANDBOXES)}
        className="flex gap-5 border-b border-[var(--oh-border)]"
      >
        {tabs.map(({ to, label }) => (
          <NavLink
            key={to}
            to={to}
            end
            className={({ isActive }) =>
              cn(
                "border-b-2 px-1 pb-2 text-sm hover:text-white",
                isActive
                  ? "border-current text-white"
                  : "border-transparent text-muted",
              )
            }
          >
            {t(label)}
          </NavLink>
        ))}
      </nav>
      <Outlet />
    </div>
  );
}
