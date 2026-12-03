import i18n from "#/i18n";
import { I18nKey } from "#/i18n/declaration";

// The agent-server reports an auto-load marketplace it could not load as a
// non-fatal ConversationErrorEvent with this code; the conversation keeps
// running without that marketplace.
export const MARKETPLACE_LOAD_ERROR_CODE = "MarketplaceLoadError";

// Its detail starts "Marketplace '<name>' (<source, credentials redacted>)".
const MARKETPLACE_NAME_RE = /^Marketplace '([^']+)'/;

/**
 * Actionable banner text for a marketplace that failed to auto-load in this
 * conversation, or null for any other error.
 *
 * The cause (a private repository this member cannot read, a missing
 * repository or ref, a network error) is not known here, so the copy is
 * conditional and never claims access was denied. The agent-server's own
 * detail (already credential-redacted) follows for diagnosis.
 */
export function getMarketplaceLoadErrorMessage(error: {
  code?: string;
  detail?: string;
}): string | null {
  if (error.code !== MARKETPLACE_LOAD_ERROR_CODE) return null;
  const detail = error.detail ?? "";
  const name = MARKETPLACE_NAME_RE.exec(detail)?.[1];
  if (!name) return null;
  const message = i18n.t(I18nKey.CONVERSATION$MARKETPLACE_LOAD_FAILED, {
    name,
  });
  return detail ? `${message}\n\n${detail}` : message;
}
