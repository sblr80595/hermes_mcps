import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { z } from 'zod';
import { defineTool } from '../../utils/define-tool.js';
import { compactJson, formatTime, listResponse } from '../../utils/format.js';
import { WatchStore } from '../../watch/store.js';
import { ChatWatch, WatchOrigin } from '../../watch/types.js';
import { TelegramService } from '../service.js';
import { telegramWakeDefaults, telegramWatchStorePath } from '../watch/config.js';

function publicWatch(watch: ChatWatch): Record<string, unknown> {
  const { wakeSecret: _secret, ...safe } = watch;
  return safe;
}

const originSchema = z.object({
  platform: z.string().min(1),
  chatId: z.string().min(1),
  chatType: z.string().min(1),
  threadId: z.string().optional(),
  userId: z.string().optional(),
  userIdAlt: z.string().optional(),
  profile: z.string().optional(),
  scopeId: z.string().optional(),
  sessionId: z.string().optional(),
  sessionKey: z.string().optional(),
});

function watchCreateSchema() {
  return {
    chat: z.string().describe('Chat id/@username from tg_list_chats or tg_find_chat'),
    objective: z.string().min(1).describe('The bounded business goal this conversation serves and its stopping condition'),
    allowedSenders: z.array(z.string()).default([])
      .describe('Optional user ids/@usernames allowed to wake Hermes (useful in groups); empty means anyone in this chat'),
    permissions: z.array(z.string()).default([])
      .describe('Explicit actions Hermes may take when woken, e.g. read, reply-within-thread'),
    wakeUrl: z.string().url().optional().describe('Hermes webhook route URL. Defaults to TELEGRAM_WATCH_DEFAULT_WAKE_URL.'),
    wakeSecret: z.string().min(1).optional().describe('Hermes route HMAC secret. Defaults to TELEGRAM_WATCH_DEFAULT_WAKE_SECRET.'),
    expiresAt: z.string().optional().describe('Optional ISO-8601 expiry; use for temporary delegated work'),
    _hermesOrigin: originSchema.optional()
      .describe('Reserved Hermes gateway return address; injected automatically by the native MCP client'),
  };
}

interface CreateArgs {
  chat: string;
  objective: string;
  allowedSenders: string[];
  permissions: string[];
  wakeUrl?: string;
  wakeSecret?: string;
  expiresAt?: string;
  _hermesOrigin?: WatchOrigin;
}

async function resolveSenders(service: TelegramService, senders: string[]): Promise<string[]> {
  return Promise.all(senders.map((sender) => service.peerId(sender)));
}

async function createWatch(service: TelegramService, store: WatchStore, args: CreateArgs): Promise<ChatWatch> {
  const defaults = telegramWakeDefaults();
  const wakeUrl = args.wakeUrl ?? defaults.url;
  const wakeSecret = args.wakeSecret ?? defaults.secret;
  if (!wakeUrl || !wakeSecret) {
    throw new Error('wakeUrl/wakeSecret are required, or set TELEGRAM_WATCH_DEFAULT_WAKE_URL and TELEGRAM_WATCH_DEFAULT_WAKE_SECRET.');
  }
  if (!args._hermesOrigin) {
    throw new Error('This watch must be created from a live Hermes gateway session so replies can return to the opening session.');
  }
  const [me, chatId, allowedSenders] = await Promise.all([
    service.me(),
    service.peerId(args.chat),
    resolveSenders(service, args.allowedSenders),
  ]);
  return store.create({
    // The watch is pinned to this Telegram account; the worker only matches its own account.
    session: me.id.toString(),
    chatId,
    objective: args.objective,
    allowedSenders,
    permissions: args.permissions,
    origin: args._hermesOrigin,
    wakeUrl,
    wakeSecret,
    expiresAt: args.expiresAt,
  });
}

export function registerTelegramWatchTools(
  server: McpServer,
  service: TelegramService,
  store = new WatchStore(telegramWatchStorePath()),
): void {
  defineTool(server, {
    name: 'tg_watch_chat',
    description:
      'Open a persistent event-driven Telegram watch without sending anything. Every new incoming message in the chat wakes the opening Hermes session in real time (requires the telegram-watch-worker service); the watch stays active across messages until explicitly closed with tg_close_chat_watch. One active watch per chat.',
    schema: watchCreateSchema(),
    annotations: { idempotentHint: false },
    handler: async (args) => {
      const watch = await createWatch(service, store, args);
      return `Watch opened without sending a message; it remains active until closed with tg_close_chat_watch. ${compactJson(publicWatch(watch))}`;
    },
  });

  defineTool(server, {
    name: 'tg_send_text_and_watch',
    description:
      'Send one Telegram text and open a persistent event-driven watch for replies in one race-safe call. Use instead of separate send+watch calls when a reply could arrive immediately. If the send fails the new watch is closed.',
    schema: {
      ...watchCreateSchema(),
      text: z.string().min(1).describe('Text message to send before waiting for replies'),
      replyTo: z.number().int().optional().describe('Message id to quote-reply to'),
    },
    annotations: { idempotentHint: false },
    handler: async ({ text, replyTo, ...args }) => {
      const watch = await createWatch(service, store, args);
      try {
        const sent = await service.sendText(args.chat, text, { replyToId: replyTo });
        return `Sent and watch active. id=${sent.id} time=${formatTime(sent.date)}. Continue listening by default; close with tg_close_chat_watch only when the sender appears finished and the objective is clear. ${compactJson(publicWatch(watch))}`;
      } catch (error) {
        await store.close(watch.id);
        throw new Error(`Message send failed; newly created watch ${watch.id} was closed to avoid an unintended listener. ${(error as Error).message}`);
      }
    },
  });

  defineTool(server, {
    name: 'tg_list_chat_watches',
    description: 'List event-driven Telegram chat watches. Secrets are never returned.',
    schema: {
      includeClosed: z.boolean().default(false),
      chat: z.string().optional().describe('Only watches for this chat id/@username'),
    },
    annotations: { readOnlyHint: true },
    handler: async ({ includeClosed, chat }) => {
      const chatId = chat ? await service.peerId(chat) : undefined;
      const watches = await store.list({ includeClosed, chatId });
      return listResponse(watches, { map: publicWatch, label: 'telegram chat watches' });
    },
  });

  defineTool(server, {
    name: 'tg_update_chat_watch',
    description: 'Update an active Telegram chat watch (objective, sender scope, permissions, expiry or wake target).',
    schema: {
      watchId: z.string(),
      objective: z.string().min(1).optional(),
      allowedSenders: z.array(z.string()).optional().describe('User ids/@usernames; empty array allows anyone in the chat'),
      permissions: z.array(z.string()).optional(),
      wakeUrl: z.string().url().optional(),
      wakeSecret: z.string().min(1).optional(),
      expiresAt: z.string().optional().describe('ISO-8601 expiry; empty string clears expiry'),
    },
    annotations: { idempotentHint: true },
    handler: async ({ watchId, allowedSenders, ...changes }) => {
      const resolved = allowedSenders ? await resolveSenders(service, allowedSenders) : undefined;
      const watch = await store.update(watchId, { ...changes, ...(resolved ? { allowedSenders: resolved } : {}) });
      return `Watch updated. ${compactJson(publicWatch(watch))}`;
    },
  });

  defineTool(server, {
    name: 'tg_close_chat_watch',
    description:
      'Explicitly close a Telegram chat watch when the sender appears finished and the objective is clear. Future messages no longer wake Hermes through this watch. Do not close merely because one message arrived.',
    schema: { watchId: z.string() },
    annotations: { idempotentHint: true },
    handler: async ({ watchId }) => {
      const watch = await store.close(watchId);
      return `Watch closed. ${compactJson(publicWatch(watch))}`;
    },
  });
}
