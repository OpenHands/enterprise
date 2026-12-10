import type { TFunction } from "i18next";
import { I18nKey } from "#/i18n/declaration";

const PURPOSE_LABELS: Record<string, I18nKey> = {
  mcp: I18nKey.SUPER_ADMIN$PROXY_ALLOWLIST_PURPOSE_MCP,
};

/** The label of a purpose; one the UI does not know yet shows as its name. */
export const purposeLabel = (t: TFunction, purpose: string) =>
  purpose in PURPOSE_LABELS ? t(PURPOSE_LABELS[purpose]) : purpose;
