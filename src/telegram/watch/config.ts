import { resolve } from 'node:path';

export function expandHome(path: string): string {
  return resolve(path.replace(/^~(?=\/|$)/, process.env.HOME || ''));
}

/** Shared by the Telegram MCP server (writer) and the watch worker (reader). */
export function telegramWatchStorePath(): string {
  return expandHome(process.env.TELEGRAM_WATCH_STORE || '~/.hermes/telegram-chat-watches.json');
}

/** Worker-owned delivery cursors; kept out of the watch store so the two processes never race on one file. */
export function telegramWatchCursorPath(): string {
  if (process.env.TELEGRAM_WATCH_CURSOR_STORE) return expandHome(process.env.TELEGRAM_WATCH_CURSOR_STORE);
  return telegramWatchStorePath().replace(/(\.json)?$/, '.cursors.json');
}

export function telegramWakeDefaults(): { url?: string; secret?: string } {
  return {
    url: process.env.TELEGRAM_WATCH_DEFAULT_WAKE_URL?.trim() || undefined,
    secret: process.env.TELEGRAM_WATCH_DEFAULT_WAKE_SECRET?.trim() || undefined,
  };
}

/** Optional channel-alert rules for the worker; absent file = alerts off. */
export function telegramAlertsConfigPath(): string {
  return expandHome(process.env.TELEGRAM_ALERTS_CONFIG || '~/.hermes/telegram-alerts.json');
}
