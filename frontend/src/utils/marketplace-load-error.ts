// The agent-server reports an auto-load marketplace it could not load as a
// non-fatal ConversationErrorEvent with this code; the conversation keeps
// running without that marketplace.
export const MARKETPLACE_LOAD_ERROR_CODE = "MarketplaceLoadError";

// Its detail starts "Marketplace '<name>' (<source, credentials redacted>)".
const MARKETPLACE_NAME_RE = /^Marketplace '([^']+)'/;

export interface MarketplaceLoadWarning {
  /** The event's id: the same failure replayed on reconnect has the same id. */
  eventId: string;
  /** The marketplace's registered name. */
  name: string;
  /** The agent-server's detail, already credential-redacted. */
  detail: string;
}

/**
 * The marketplace load warning an event carries, or null for any other event.
 *
 * These warnings are non-fatal and are kept apart from the conversation's
 * error banner: the cause (a private repository this member cannot read, a
 * missing repository or ref, a network error) is not known here, so the copy
 * shown for them is conditional and never claims access was denied.
 */
export function parseMarketplaceLoadError(event: {
  id?: string;
  kind?: string;
  code?: string;
  detail?: string;
}): MarketplaceLoadWarning | null {
  if (event.kind !== "ConversationErrorEvent") return null;
  if (event.code !== MARKETPLACE_LOAD_ERROR_CODE) return null;
  if (!event.id) return null;
  const detail = event.detail ?? "";
  const name = MARKETPLACE_NAME_RE.exec(detail)?.[1];
  if (!name) return null;
  return { eventId: event.id, name, detail };
}
