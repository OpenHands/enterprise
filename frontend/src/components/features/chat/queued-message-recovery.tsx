import { useTranslation } from "react-i18next";
import { useRecoverPendingMessage } from "#/hooks/mutation/use-recover-pending-message";
import { useUnresolvedPendingMessages } from "#/hooks/query/use-unresolved-pending-messages";
import { useUserConversation } from "#/hooks/query/use-user-conversation";
import { I18nKey } from "#/i18n/declaration";
import { displayErrorToast } from "#/utils/custom-toast-handlers";
import { ImageCarousel } from "../images/image-carousel";

export function QueuedMessageRecovery({
  conversationId,
}: {
  conversationId: string;
}) {
  const { t } = useTranslation();
  const { data: conversation } = useUserConversation(conversationId);
  const canRecover = !!conversation && !conversation.trajectory_ingress;
  const { data: messages } = useUnresolvedPendingMessages(
    conversationId,
    canRecover,
  );
  const { mutate, isPending } = useRecoverPendingMessage(conversationId);

  if (!canRecover || !messages?.length) return null;

  const onError = () => displayErrorToast(t(I18nKey.ERROR$GENERIC));

  return (
    <details className="rounded-lg border border-neutral-600 bg-neutral-800 px-3 py-2 text-sm text-neutral-200">
      <summary className="cursor-pointer font-semibold">
        {t(I18nKey.CHAT_INTERFACE$QUEUED_MESSAGES_NEED_ATTENTION)} (
        {messages.length})
      </summary>
      <ul className="mt-2 max-h-52 space-y-3 overflow-y-auto">
        {messages.map((message) => {
          const canRetry = message.delivery_status === "retryable";
          const text = message.content
            .flatMap((part) => (part.type === "text" ? [part.text] : []))
            .join("\n");
          const images = message.content.flatMap((part) =>
            part.type === "image" ? part.image_urls : [],
          );
          return (
            <li
              key={message.id}
              className="space-y-2 border-t border-neutral-600 pt-2"
            >
              <p className="whitespace-pre-wrap break-words">{text}</p>
              {images.length > 0 && (
                <ImageCarousel size="small" images={images} />
              )}
              <p className="text-xs text-neutral-300">
                {t(
                  canRetry
                    ? I18nKey.CHAT_INTERFACE$QUEUED_MESSAGE_UNSENT
                    : I18nKey.CHAT_INTERFACE$QUEUED_MESSAGE_UNCONFIRMED,
                )}
              </p>
              <div className="flex flex-wrap gap-2">
                {canRetry && (
                  <button
                    type="button"
                    className="rounded border border-neutral-600 px-2 py-1 hover:bg-neutral-700 disabled:opacity-50"
                    disabled={
                      isPending || conversation.sandbox_status !== "RUNNING"
                    }
                    onClick={() =>
                      mutate(
                        { messageId: message.id, action: "retry" },
                        { onError },
                      )
                    }
                  >
                    {t(I18nKey.CONVERSATION$RETRY)}
                  </button>
                )}
                <button
                  type="button"
                  className="rounded border border-neutral-600 px-2 py-1 hover:bg-neutral-700 disabled:opacity-50"
                  disabled={isPending}
                  onClick={() =>
                    mutate(
                      { messageId: message.id, action: "resolve" },
                      { onError },
                    )
                  }
                >
                  {t(I18nKey.CHAT_INTERFACE$RESOLVE_QUEUED_MESSAGE)}
                </button>
              </div>
            </li>
          );
        })}
      </ul>
    </details>
  );
}
