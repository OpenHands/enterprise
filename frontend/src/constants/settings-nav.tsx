import {
  AppWindow,
  BarChart2,
  Bot,
  Briefcase,
  Cpu,
  DollarSign,
  Gauge,
  LayoutDashboard,
  Route,
  ScrollText,
  Shield,
  Users,
  Wallet,
} from "lucide-react";
import CreditCardIcon from "#/icons/credit-card.svg?react";
import KeyIcon from "#/icons/key.svg?react";
import MemoryIcon from "#/icons/memory_icon.svg?react";
import RobotIcon from "#/icons/u-robot.svg?react";
import ServerProcessIcon from "#/icons/server-process.svg?react";
import SkillsIcon from "#/icons/skills.svg?react";
import CircuitIcon from "#/icons/u-circuit.svg?react";
import PuzzlePieceIcon from "#/icons/u-puzzle-piece.svg?react";
import UserIcon from "#/icons/user.svg?react";

export type SettingsNavSection = "org" | "settings" | "user" | "billing";

export interface SettingsNavItem {
  includeDescendants?: boolean;
  icon: React.ReactElement;
  to: string;
  text: string;
  /** Short grey subline under the page title (`settings.tsx`). */
  subtitle: string;
  section?: SettingsNavSection;
  // Greyed out (and its route redirects to ``/settings/agent``) while the
  // personal-scope active agent is ACP, which manages its own LLM and
  // condenser. MCP is intentionally NOT flagged: its servers are forwarded to
  // the ACP subprocess at session creation. Drives both the nav disable in
  // ``use-settings-nav-items.ts`` and the redirect in ``routes/settings.tsx``.
  disabledByAcp?: boolean;
  /** Kept for titles/flags but rendered in the account dropdown, not the rail. */
  menuOnly?: boolean;
}

const ICON_SIZE = 16;

export const SAAS_NAV_ITEMS: SettingsNavItem[] = [
  {
    icon: <LayoutDashboard className="size-4" strokeWidth={2} aria-hidden />,
    to: "/settings/usage-monitoring",
    text: "SETTINGS$NAV_ADMIN_DASHBOARD",
    subtitle: "SETTINGS$PAGE_USAGE_MONITORING_SUBLINE",
    section: "org",
  },
  {
    icon: <Briefcase className="size-4" strokeWidth={2} aria-hidden />,
    to: "/settings/org",
    text: "SETTINGS$NAV_ORGANIZATION",
    subtitle: "SETTINGS$PAGE_ORGANIZATION_SUBLINE",
    section: "org",
  },
  {
    icon: <Users className="size-4" strokeWidth={2} aria-hidden />,
    to: "/settings/org-members",
    text: "SETTINGS$NAV_ORG_MEMBERS",
    subtitle: "SETTINGS$PAGE_ORG_MEMBERS_SUBLINE",
    section: "org",
  },
  {
    icon: <ScrollText className="size-4" strokeWidth={2} aria-hidden />,
    to: "/settings/audit-log",
    text: "SETTINGS$NAV_AUDIT_LOG",
    subtitle: "SETTINGS$PAGE_AUDIT_LOG_SUBLINE",
    section: "org",
  },
  {
    icon: <Bot className="size-4" strokeWidth={2} aria-hidden />,
    to: "/settings/service-accounts",
    text: "SETTINGS$NAV_SERVICE_ACCOUNTS",
    subtitle: "SETTINGS$PAGE_SERVICE_ACCOUNTS_SUBLINE",
    section: "org",
  },
  {
    icon: <DollarSign className="size-4" strokeWidth={2} aria-hidden />,
    to: "/settings/budgets",
    text: "SETTINGS$NAV_BUDGETS",
    subtitle: "SETTINGS$PAGE_BUDGETS_SUBLINE",
    section: "org",
  },
  {
    icon: <CreditCardIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings/credits",
    text: "SETTINGS$NAV_CREDITS",
    subtitle: "SETTINGS$PAGE_CREDITS_SUBLINE",
    section: "org",
  },
  {
    icon: <Cpu className="size-4" strokeWidth={2} aria-hidden />,
    to: "/settings/sandbox-access",
    text: "SETTINGS$NAV_SANDBOX_ACCESS",
    subtitle: "SETTINGS$PAGE_SANDBOX_ACCESS_SUBLINE",
    section: "org",
  },
  {
    icon: <CircuitIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings/org-defaults",
    text: "COMMON$LANGUAGE_MODEL_LLM",
    subtitle: "SETTINGS$PAGE_LLM_SUBLINE",
    section: "settings",
  },
  {
    icon: <Route className="size-4" strokeWidth={2} aria-hidden />,
    to: "/settings/org-defaults/model-router",
    text: "SETTINGS$NAV_MODEL_ROUTER",
    subtitle: "SETTINGS$PAGE_MODEL_ROUTER_SUBLINE",
    section: "settings",
  },
  {
    icon: <RobotIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings/agent",
    text: "SETTINGS$AGENT",
    subtitle: "SETTINGS$PAGE_AGENT_SUBLINE",
    section: "settings",
  },
  // OHE-3456: supersedes the Agent item once ``enable_agent_profiles_page``
  // is on (``use-settings-nav-items.ts`` drops ``/settings/agent`` then).
  {
    icon: <RobotIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings/agents",
    text: "SETTINGS$NAV_AGENT_PROFILES",
    subtitle: "SETTINGS$PAGE_AGENT_PROFILES_SUBLINE",
    section: "settings",
  },
  {
    icon: <MemoryIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings/agent-context",
    text: "SETTINGS$AGENT_CONTEXT",
    subtitle: "SETTINGS$PAGE_AGENT_CONTEXT_SUBLINE",
    section: "settings",
    // Persistent memory only applies to the OpenHands agent, as the inline
    // section this page replaces did.
    disabledByAcp: true,
  },
  {
    icon: <MemoryIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings/org-defaults/condenser",
    text: "SETTINGS$NAV_CONDENSER",
    subtitle: "SETTINGS$PAGE_CONDENSER_SUBLINE",
    section: "settings",
  },
  {
    icon: <Shield className="size-4" strokeWidth={2} aria-hidden />,
    to: "/settings/org-defaults/verification",
    text: "SETTINGS$NAV_VERIFICATION",
    subtitle: "SETTINGS$PAGE_VERIFICATION_SUBLINE",
    section: "settings",
  },
  // enterprise#1876 -- flag-gated (``enable_conversation_limits_page``).
  {
    icon: <Gauge className="size-4" strokeWidth={2} aria-hidden />,
    to: "/settings/org-defaults/conversation-limits",
    text: "SETTINGS$NAV_CONVERSATION_LIMITS",
    subtitle: "SETTINGS$PAGE_CONVERSATION_LIMITS_SUBLINE",
    section: "settings",
  },
  {
    icon: <CircuitIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings",
    text: "COMMON$LANGUAGE_MODEL_LLM",
    subtitle: "SETTINGS$PAGE_LLM_SUBLINE",
    section: "settings",
    disabledByAcp: true,
  },
  {
    icon: <MemoryIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings/condenser",
    text: "SETTINGS$NAV_CONDENSER",
    subtitle: "SETTINGS$PAGE_CONDENSER_SUBLINE",
    section: "settings",
    disabledByAcp: true,
  },
  {
    icon: <Shield className="size-4" strokeWidth={2} aria-hidden />,
    to: "/settings/verification",
    text: "SETTINGS$NAV_VERIFICATION",
    subtitle: "SETTINGS$PAGE_VERIFICATION_SUBLINE",
    section: "settings",
  },
  // The member's own default, below the organization's. Flag-gated
  // (``enable_conversation_limits_page``).
  {
    icon: <Gauge className="size-4" strokeWidth={2} aria-hidden />,
    to: "/settings/conversation-limits",
    text: "SETTINGS$NAV_CONVERSATION_LIMITS",
    subtitle: "SETTINGS$PAGE_CONVERSATION_LIMITS_SUBLINE",
    section: "settings",
  },
  {
    icon: <KeyIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings/api-keys",
    text: "SETTINGS$NAV_API_KEYS",
    subtitle: "SETTINGS$PAGE_API_KEYS_SUBLINE",
    section: "settings",
  },
  {
    icon: <KeyIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings/secrets",
    text: "SETTINGS$NAV_SECRETS",
    subtitle: "SETTINGS$PAGE_SECRETS_SUBLINE",
    section: "settings",
  },
  {
    icon: <ServerProcessIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings/mcp",
    text: "SETTINGS$NAV_MCP",
    subtitle: "SETTINGS$PAGE_MCP_SUBLINE",
    section: "settings",
  },
  {
    icon: (
      <SkillsIcon width={ICON_SIZE} height={ICON_SIZE} aria-hidden="true" />
    ),
    to: "/settings/skills",
    text: "SETTINGS$NAV_SKILLS",
    subtitle: "SETTINGS$PAGE_SKILLS_SUBLINE",
    section: "settings",
  },
  {
    icon: <PuzzlePieceIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings/integrations",
    text: "SETTINGS$NAV_INTEGRATIONS",
    subtitle: "SETTINGS$PAGE_INTEGRATIONS_SUBLINE",
    section: "settings",
  },
  {
    icon: <CreditCardIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings/billing",
    text: "SETTINGS$NAV_BILLING",
    subtitle: "SETTINGS$PAGE_BILLING_SUBLINE",
    section: "billing",
  },
  {
    icon: <UserIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings/user",
    text: "SETTINGS$NAV_USER",
    subtitle: "SETTINGS$PAGE_USER_SUBLINE",
    section: "user",
  },
  {
    icon: <AppWindow className="size-4" strokeWidth={2} aria-hidden />,
    to: "/settings/app",
    text: "SETTINGS$NAV_APPLICATION",
    subtitle: "SETTINGS$PAGE_APPLICATION_SUBLINE",
    section: "user",
  },
  {
    icon: <BarChart2 className="size-4" strokeWidth={2} aria-hidden />,
    to: "/settings/quota",
    text: "SETTINGS$NAV_QUOTA",
    subtitle: "SETTINGS$PAGE_QUOTA_SUBLINE",
    section: "user",
  },
];

// Kept out of SAAS_NAV_ITEMS: it is only shown in a SaaS team org, which
// `useSettingsNavItems` decides at runtime.
export const YOUR_BUDGET_NAV_ITEM: SettingsNavItem = {
  icon: <Wallet className="size-4" strokeWidth={2} aria-hidden />,
  to: "/settings/your-budget",
  text: "SETTINGS$NAV_YOUR_BUDGET",
  subtitle: "SETTINGS$PAGE_YOUR_BUDGET_SUBLINE",
  section: "user",
};

export const OSS_NAV_ITEMS: SettingsNavItem[] = [
  {
    icon: <RobotIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings/agent",
    text: "SETTINGS$AGENT",
    subtitle: "SETTINGS$PAGE_AGENT_SUBLINE",
  },
  {
    icon: <CircuitIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings",
    text: "SETTINGS$NAV_LLM",
    subtitle: "SETTINGS$PAGE_LLM_SUBLINE",
    disabledByAcp: true,
  },
  {
    icon: <MemoryIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings/condenser",
    text: "SETTINGS$NAV_CONDENSER",
    subtitle: "SETTINGS$PAGE_CONDENSER_SUBLINE",
    disabledByAcp: true,
  },
  {
    icon: <Shield className="size-4" strokeWidth={2} aria-hidden />,
    to: "/settings/verification",
    text: "SETTINGS$NAV_VERIFICATION",
    subtitle: "SETTINGS$PAGE_VERIFICATION_SUBLINE",
  },
  // enterprise#1876 -- flag-gated (``enable_conversation_limits_page``).
  {
    icon: <Gauge className="size-4" strokeWidth={2} aria-hidden />,
    to: "/settings/conversation-limits",
    text: "SETTINGS$NAV_CONVERSATION_LIMITS",
    subtitle: "SETTINGS$PAGE_CONVERSATION_LIMITS_SUBLINE",
  },
  {
    icon: <ServerProcessIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings/mcp",
    text: "SETTINGS$NAV_MCP",
    subtitle: "SETTINGS$PAGE_MCP_SUBLINE",
  },
  {
    icon: (
      <SkillsIcon width={ICON_SIZE} height={ICON_SIZE} aria-hidden="true" />
    ),
    to: "/settings/skills",
    text: "SETTINGS$NAV_SKILLS",
    subtitle: "SETTINGS$PAGE_SKILLS_SUBLINE",
  },
  {
    icon: <PuzzlePieceIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings/integrations",
    text: "SETTINGS$NAV_INTEGRATIONS",
    subtitle: "SETTINGS$PAGE_INTEGRATIONS_SUBLINE",
  },
  {
    icon: <AppWindow className="size-4" strokeWidth={2} aria-hidden />,
    to: "/settings/app",
    text: "SETTINGS$NAV_APPLICATION",
    subtitle: "SETTINGS$PAGE_APPLICATION_SUBLINE",
    menuOnly: true,
  },
  {
    icon: <KeyIcon width={ICON_SIZE} height={ICON_SIZE} />,
    to: "/settings/secrets",
    text: "SETTINGS$NAV_SECRETS",
    subtitle: "SETTINGS$PAGE_SECRETS_SUBLINE",
  },
];
