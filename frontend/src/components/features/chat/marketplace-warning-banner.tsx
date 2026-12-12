import React from "react";
import { useTranslation } from "react-i18next";
import { TriangleAlert, X } from "lucide-react";
import { I18nKey } from "#/i18n/declaration";
import {
  useMarketplaceWarnings,
  useMarketplaceWarningStore,
} from "#/stores/marketplace-warning-store";
import type { MarketplaceLoadWarning } from "#/utils/marketplace-load-error";

function MarketplaceWarning({
  warning,
  onDismiss,
}: {
  warning: MarketplaceLoadWarning;
  onDismiss: () => void;
}) {
  const { t } = useTranslation();
  const [showDetail, setShowDetail] = React.useState(false);

  return (
    <div
      role="status"
      className="w-full rounded-lg p-2 border border-[#E3A008] bg-[#3D2E05] flex gap-2 items-start text-white"
      data-testid="marketplace-warning-banner"
      data-marketplace={warning.name}
    >
      <TriangleAlert
        className="h-4 w-4 mt-0.5 shrink-0 text-[#FACA15]"
        aria-hidden
      />
      <div className="min-w-0 flex-1">
        <p
          className="whitespace-pre-wrap break-words"
          data-testid="marketplace-warning-message"
        >
          {t(I18nKey.CONVERSATION$MARKETPLACE_LOAD_FAILED, {
            name: warning.name,
          })}
        </p>
        {warning.detail && (
          <>
            <button
              type="button"
              className="mt-1 text-xs underline font-semibold cursor-pointer"
              onClick={() => setShowDetail((prev) => !prev)}
              aria-expanded={showDetail}
              data-testid="marketplace-warning-toggle"
            >
              {showDetail
                ? t(I18nKey.COMMON$VIEW_LESS)
                : t(I18nKey.COMMON$VIEW_MORE)}
            </button>
            {showDetail && (
              <p
                className="mt-1 text-xs whitespace-pre-wrap break-words text-white/80"
                data-testid="marketplace-warning-detail"
              >
                {warning.detail}
              </p>
            )}
          </>
        )}
      </div>
      <button
        type="button"
        onClick={onDismiss}
        className="shrink-0 rounded-md p-1 hover:bg-black/10 cursor-pointer"
        aria-label={t(I18nKey.BUTTON$CLOSE)}
        data-testid="marketplace-warning-dismiss"
      >
        <X className="h-4 w-4" />
      </button>
    </div>
  );
}

/** The conversation's marketplace load warnings, one per marketplace. */
export function MarketplaceWarningBanner({
  conversationId,
}: {
  conversationId: string | undefined;
}) {
  const warnings = useMarketplaceWarnings(conversationId);
  const dismiss = useMarketplaceWarningStore(
    (state) => state.dismissMarketplaceWarning,
  );
  if (!conversationId || warnings.length === 0) return null;

  return (
    <div className="flex flex-col gap-2" data-testid="marketplace-warnings">
      {warnings.map((warning) => (
        <MarketplaceWarning
          key={warning.eventId}
          warning={warning}
          onDismiss={() => dismiss(conversationId, warning.eventId)}
        />
      ))}
    </div>
  );
}
