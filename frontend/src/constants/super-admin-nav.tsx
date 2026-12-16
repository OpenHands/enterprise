import {
  BadgeCheck,
  Building2,
  ClipboardList,
  Cpu,
  KeyRound,
  LayoutDashboard,
  Plug,
  ScrollText,
  ServerCog,
  ShieldCheck,
  Users,
  Workflow,
} from "lucide-react";
import { SettingsNavItem } from "#/constants/settings-nav";

export const SUPER_ADMIN_PATHS = {
  root: "/super-admin",
  setup: "/super-admin/setup",
  organizations: "/super-admin/organizations",
  users: "/super-admin/users",
  admins: "/super-admin/admins",
  auditLog: "/super-admin/audit-log",
  instance: "/super-admin/instance",
  authProviders: "/super-admin/auth-providers",
  automations: "/super-admin/automations",
  sandboxSpecs: "/super-admin/sandbox-specs",
  sandboxQuotas: "/super-admin/sandbox-specs/quotas",
  proxyAllowlist: "/super-admin/proxy-allowlist",
  license: "/super-admin/license",
} as const;

export const SUPER_ADMIN_SETUP_ITEM: SettingsNavItem = {
  icon: <ClipboardList className="size-4" strokeWidth={2} aria-hidden />,
  to: SUPER_ADMIN_PATHS.setup,
  text: "SUPER_ADMIN$SETUP_GUIDE",
  subtitle: "SUPER_ADMIN$SETUP_SUBLINE",
};

/**
 * Jump into the Super Admin app from the account menu and the top of the
 * Settings rail. Not one of the Settings pages.
 */
export const SUPER_ADMIN_ENTRY_ITEM: SettingsNavItem = {
  icon: <ShieldCheck className="size-4" strokeWidth={2} aria-hidden />,
  to: SUPER_ADMIN_PATHS.root,
  text: "SUPER_ADMIN$TITLE",
  subtitle: "SUPER_ADMIN$OVERVIEW_SUBLINE",
};

export const SUPER_ADMIN_NAV_ITEMS: SettingsNavItem[] = [
  {
    icon: <LayoutDashboard className="size-4" strokeWidth={2} aria-hidden />,
    to: SUPER_ADMIN_PATHS.root,
    text: "SUPER_ADMIN$NAV_OVERVIEW",
    subtitle: "SUPER_ADMIN$OVERVIEW_SUBLINE",
  },
  {
    icon: <Building2 className="size-4" strokeWidth={2} aria-hidden />,
    to: SUPER_ADMIN_PATHS.organizations,
    text: "SUPER_ADMIN$NAV_ORGANIZATIONS",
    subtitle: "SUPER_ADMIN$ORGANIZATIONS_SUBLINE",
  },
  {
    icon: <Users className="size-4" strokeWidth={2} aria-hidden />,
    to: SUPER_ADMIN_PATHS.users,
    text: "SUPER_ADMIN$NAV_USERS",
    subtitle: "SUPER_ADMIN$USERS_SUBLINE",
  },
  {
    icon: <ShieldCheck className="size-4" strokeWidth={2} aria-hidden />,
    to: SUPER_ADMIN_PATHS.admins,
    text: "SUPER_ADMIN$NAV_ADMINS",
    subtitle: "SUPER_ADMIN$ADMINS_SUBLINE",
  },
  // Listed only while the audit log is turned on (see `SuperAdminLayout`).
  {
    icon: <ScrollText className="size-4" strokeWidth={2} aria-hidden />,
    to: SUPER_ADMIN_PATHS.auditLog,
    text: "SETTINGS$NAV_AUDIT_LOG",
    subtitle: "SUPER_ADMIN$AUDIT_LOG_SUBLINE",
  },
  {
    icon: <ServerCog className="size-4" strokeWidth={2} aria-hidden />,
    to: SUPER_ADMIN_PATHS.instance,
    text: "SUPER_ADMIN$NAV_INSTANCE",
    subtitle: "SUPER_ADMIN$INSTANCE_SUBLINE",
  },
  {
    icon: <Workflow className="size-4" strokeWidth={2} aria-hidden />,
    to: SUPER_ADMIN_PATHS.automations,
    text: "SUPER_ADMIN$POLICY_AUTOMATIONS",
    subtitle: "SUPER_ADMIN$POLICY_AUTOMATIONS_HINT",
  },
  {
    icon: <Cpu className="size-4" strokeWidth={2} aria-hidden />,
    to: SUPER_ADMIN_PATHS.sandboxSpecs,
    text: "SUPER_ADMIN$POLICY_SANDBOXES",
    subtitle: "SUPER_ADMIN$SANDBOXES_SUBLINE",
    includeDescendants: true,
  },
  {
    icon: <KeyRound className="size-4" strokeWidth={2} aria-hidden />,
    to: SUPER_ADMIN_PATHS.authProviders,
    text: "SUPER_ADMIN$NAV_AUTH_PROVIDERS",
    subtitle: "SUPER_ADMIN$AUTH_PROVIDERS_SUBLINE",
  },
  {
    icon: <Plug className="size-4" strokeWidth={2} aria-hidden />,
    to: SUPER_ADMIN_PATHS.proxyAllowlist,
    text: "SUPER_ADMIN$NAV_PROXY_ALLOWLIST",
    subtitle: "SUPER_ADMIN$PROXY_ALLOWLIST_SUBLINE",
  },
  {
    icon: <BadgeCheck className="size-4" strokeWidth={2} aria-hidden />,
    to: SUPER_ADMIN_PATHS.license,
    text: "SUPER_ADMIN$NAV_LICENSE",
    subtitle: "SUPER_ADMIN$LICENSE_SUBLINE",
  },
];
