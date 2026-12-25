import { useTranslation } from "react-i18next";
import { NavLink } from "react-router";
import type {
  SandboxProvider,
  SandboxSpecProvider,
} from "#/api/sandbox-specs-service/sandbox-specs.types";
import {
  useSandboxProviderCount,
  useSandboxProviders,
} from "#/hooks/query/use-sandbox-providers";
import { I18nKey } from "#/i18n/declaration";
import { SUPER_ADMIN_PATHS } from "#/constants/super-admin-nav";
import { cn } from "#/utils/utils";

const PROVIDER_NAMES: Record<string, string> = {
  remote: "Runtime API",
  opensandbox: "OpenSandbox",
  docker: "Docker",
  e2b: "E2B",
  "k8s-agent-sandbox": "Kubernetes agent-sandbox",
};

const providerName = (name: string) => PROVIDER_NAMES[name] ?? name;

/** Says how many sandboxes a provider that gets no new ones still has. */
function KeptProvider({ name }: { name: string }) {
  const { t } = useTranslation();
  const { data } = useSandboxProviderCount(name);
  if (!data) {
    return null;
  }
  let message = I18nKey.SUPER_ADMIN$SANDBOX_PROVIDER_COUNT;
  if (!data.is_complete) {
    message = I18nKey.SUPER_ADMIN$SANDBOX_PROVIDER_COUNT_AT_LEAST;
  } else if (data.sandboxes === 0) {
    message = I18nKey.SUPER_ADMIN$SANDBOX_PROVIDER_EMPTY;
  }
  return (
    <p
      data-testid={`super-admin-sandbox-provider-${name}`}
      className="text-xs text-tertiary-alt"
    >
      {t(message, {
        provider: providerName(name),
        sandboxes: data.sandboxes,
        running: data.running,
      })}
    </p>
  );
}

function ProviderTabs({
  providers,
  current,
}: {
  providers: SandboxProvider[];
  current: SandboxSpecProvider | undefined;
}) {
  const { t } = useTranslation();
  return (
    <nav
      aria-label={t(I18nKey.SUPER_ADMIN$SANDBOX_PROVIDER_TABS)}
      className="flex gap-4"
    >
      {providers.map(({ name, is_active: isActive }) => (
        <NavLink
          key={name}
          to={`${SUPER_ADMIN_PATHS.sandboxSpecs}?provider=${name}`}
          data-testid={`super-admin-sandbox-provider-tab-${name}`}
          aria-current={name === current ? "page" : undefined}
          className={cn(
            "text-sm hover:text-white",
            name === current ? "text-white underline" : "text-muted",
          )}
        >
          {isActive
            ? t(I18nKey.SUPER_ADMIN$SANDBOX_PROVIDER_ACTIVE, {
                provider: providerName(name),
              })
            : providerName(name)}
        </NavLink>
      ))}
    </nav>
  );
}

/** For a deployment with more than one sandbox provider: which one's specs to
 * show, and what the others still have. Nothing for a deployment with one. */
export function SandboxProviders({
  current,
}: {
  current: SandboxSpecProvider | undefined;
}) {
  const { data: providers = [] } = useSandboxProviders();
  if (providers.length < 2) {
    return null;
  }
  const withSpecs = providers.filter((provider) => provider.has_specs);
  return (
    <div className="flex flex-col gap-2">
      {withSpecs.length > 1 ? (
        <ProviderTabs providers={withSpecs} current={current} />
      ) : null}
      {providers
        .filter((provider) => !provider.is_active)
        .map(({ name }) => (
          <KeptProvider key={name} name={name} />
        ))}
    </div>
  );
}
