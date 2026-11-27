import { Api } from 'telegram';
import { entityName, mediaSummary } from '../format.js';
import { hermesV2Headers } from '../../watch/webhook.js';
import { ChatWatch } from '../../watch/types.js';
import { WakeOutcome, WatchMessage } from './engine.js';

export const TELEGRAM_WATCH_EVENT = 'telegram.chat_watch.message';

/** Project a gramjs message; undefined for service messages (joins, pins, …). */
export function toWatchMessage(message: Api.Message): WatchMessage | undefined {
  if (message.action || message.chatId === undefined) return undefined;
  const sender = message.sender as { username?: string } | undefined;
  const out: WatchMessage = {
    chatId: message.chatId.toString(),
    messageId: message.id,
    date: message.date,
    out: Boolean(message.out),
  };
  if (message.senderId !== undefined) out.senderId = message.senderId.toString();
  const senderName = entityName(message.sender);
  if (senderName) out.senderName = senderName;
  if (sender?.username) out.senderUsername = sender.username;
  const chatName = entityName(message.chat);
  if (chatName) out.chatName = chatName;
  if (message.message) out.text = message.message;
  const media = mediaSummary(message.media);
  if (media) out.media = media;
  if (message.replyTo?.replyToMsgId) out.replyToId = message.replyTo.replyToMsgId;
  if (message.fwdFrom) out.forwarded = true;
  return out;
}

export function buildTelegramWakePayload(watch: ChatWatch, message: WatchMessage): Record<string, unknown> {
  const { wakeSecret: _secret, ...safeWatch } = watch;
  const hints: string[] = [];
  if (message.media?.type === 'voice') hints.push('Voice note: transcribe it with tg_transcribe_message.');
  else if (message.media) hints.push('Has media: fetch it with tg_get_media if needed.');
  return {
    event_type: TELEGRAM_WATCH_EVENT,
    watch: safeWatch,
    watch_control: {
      status: 'active',
      defaultAction: 'continue_listening',
      continueListening: true,
      closeTool: 'tg_close_chat_watch',
      closeArgs: { watchId: watch.id },
      instruction: [
        'This Telegram watch remains active after this message.',
        'Do not close this watch just because one message arrived; people often send one thought across several messages.',
        'If the message may be incomplete or more context is useful, take no close action and continue listening.',
        `Only when the sender appears finished and the objective is clear, call tg_close_chat_watch with watchId ${watch.id}.`,
      ].join(' '),
    },
    telegram: {
      account: watch.session,
      chatId: message.chatId,
      chatName: message.chatName,
      senderId: message.senderId,
      senderName: message.senderName,
      senderUsername: message.senderUsername,
      message: {
        id: message.messageId,
        time: new Date(message.date * 1000).toISOString(),
        text: message.text,
        media: message.media,
        replyToId: message.replyToId,
        forwarded: message.forwarded,
      },
      ...(hints.length > 0 ? { hints } : {}),
    },
  };
}

export async function wakeTelegramWatch(
  watch: ChatWatch,
  message: WatchMessage,
  timeoutMs = 30_000,
): Promise<WakeOutcome> {
  const bytes = Buffer.from(JSON.stringify(buildTelegramWakePayload(watch, message)));
  // Request id is stable per watch+message, so Hermes deduplicates any re-delivery.
  const requestId = `${watch.id}:${message.chatId}:${message.messageId}`;
  const response = await fetch(watch.wakeUrl, {
    method: 'POST',
    headers: hermesV2Headers(bytes, watch.wakeSecret, requestId),
    body: bytes,
    signal: AbortSignal.timeout(timeoutMs),
  });
  const text = await response.text().catch(() => '');
  return { ok: response.ok, status: response.status, ...(response.ok ? {} : { error: text.slice(0, 500) }) };
}
