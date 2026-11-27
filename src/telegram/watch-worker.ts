#!/usr/bin/env node

// Telegram watch worker: a long-running MTProto connection that receives
// new-message updates in real time and wakes Hermes for messages in watched
// chats. Telegram counterpart of the WAHA watch listener and the Gmail worker.
//
//   incoming Telegram message → NewMessage update → match watch store
//     → signed Hermes webhook V2 → wake the session that opened the watch
//
// A periodic catch-up sweep (per-watch message-id cursor) recovers anything
// missed while disconnected or while Hermes was down.

import { NewMessage, NewMessageEvent } from 'telegram/events/index.js';
import { TelegramService } from './service.js';
import { WatchStore } from '../watch/store.js';
import { telegramWatchCursorPath, telegramWatchStorePath } from './watch/config.js';
import { TelegramCursorStore } from './watch/cursors.js';
import { CachedWatchList, TelegramWatchEngine, WatchMessage } from './watch/engine.js';
import { toWatchMessage, wakeTelegramWatch } from './watch/wake.js';
import { alertMatches, alertWatch, appendAlertLog, formatAlert, loadAlertConfig, REMINDER_DELAY_SECONDS } from './alerts.js';
import { telegramAlertsConfigPath } from './watch/config.js';

function log(entry: Record<string, unknown>): void {
  console.error(JSON.stringify({ time: new Date().toISOString(), ...entry }));
}

async function main(): Promise<void> {
  const apiId = Number(process.env.TELEGRAM_API_ID);
  const apiHash = process.env.TELEGRAM_API_HASH;
  const session = process.env.TELEGRAM_SESSION;
  if (!apiId || !apiHash || !session) {
    throw new Error('TELEGRAM_API_ID, TELEGRAM_API_HASH and TELEGRAM_SESSION are required (run `npm run telegram:login`).');
  }
  const reconcileSeconds = Number(process.env.TELEGRAM_WATCH_RECONCILE_SECONDS || 60);
  const wakeTimeoutMs = Number(process.env.TELEGRAM_WATCH_WAKE_TIMEOUT_MS || 30_000);

  const service = new TelegramService({ apiId, apiHash, session, connectionRetries: 10 });
  const client = await service.ensure();
  const me = await service.me();
  const account = me.id.toString();

  const store = new WatchStore(telegramWatchStorePath());
  const watches = new CachedWatchList(store, account);
  const cursors = await TelegramCursorStore.load(telegramWatchCursorPath());

  const engine = new TelegramWatchEngine({
    account,
    listWatches: () => watches.active(),
    cursors,
    fetchAfter: (chatId, minId) => fetchAfter(chatId, minId),
    wake: (watch, message) => wakeTelegramWatch(watch, message, wakeTimeoutMs),
    log,
  });

  const fetchAfter = async (chatId: string, minId: number): Promise<WatchMessage[]> =>
    (await service.messagesAfter(chatId, minId))
      .map(toWatchMessage)
      .filter((message): message is WatchMessage => message !== undefined);

  // Channel alerts (optional): selected posts → Saved Messages, same delivery guarantees.
  const engines: TelegramWatchEngine[] = [engine];
  const alertsPath = telegramAlertsConfigPath();
  const alerts = await loadAlertConfig(alertsPath);
  if (alerts) {
    const rules = await Promise.all(alerts.rules.map(async (rule) => ({ rule, chatId: await service.peerId(rule.chat) })));
    const byChat = new Map(rules.map((item) => [item.chatId, item.rule]));
    const alertWatches = rules.map(({ rule, chatId }) => alertWatch(rule, chatId, account, alerts.since));
    engines.push(new TelegramWatchEngine({
      account,
      listWatches: async () => alertWatches,
      cursors: await TelegramCursorStore.load(alertsPath.replace(/(\.json)?$/, '.cursors.json')),
      fetchAfter,
      wake: async (_watch, message) => {
        const rule = byChat.get(message.chatId);
        if (!rule) return { ok: true, status: 204 };
        const matched = alertMatches(rule, message.text);
        // Log before sending: a failed log write blocks the cursor and is retried.
        if (alerts.log) await appendAlertLog(alerts.log, rule, message, matched);
        if (!matched) return { ok: true, status: 204 }; // filtered out
        await service.sendPlain(alerts.target, formatAlert(rule, message), {
          reminderInSeconds: alerts.reminder ? REMINDER_DELAY_SECONDS : undefined,
        });
        return { ok: true, status: 200 };
      },
      log,
    }));
    log({ type: 'alerts_enabled', config: alertsPath, target: alerts.target, log: alerts.log, rules: rules.map(({ rule, chatId }) => ({ name: rule.name, chatId })) });
  }

  client.addEventHandler((event: NewMessageEvent) => {
    void (async () => {
      const raw = event.message;
      const chatId = raw.chatId?.toString();
      if (!chatId) return;
      const interested = [];
      for (const candidate of engines) if (await candidate.isWatched(chatId)) interested.push(candidate);
      if (interested.length === 0) return;
      // Resolve names only for watched chats: these may cost an API call.
      await Promise.all([raw.getSender().catch(() => undefined), raw.getChat().catch(() => undefined)]);
      const message = toWatchMessage(raw);
      if (message) await Promise.all(interested.map((candidate) => candidate.onMessage(message)));
    })().catch((error) => log({ type: 'event_error', error: (error as Error).message }));
  }, new NewMessage({ incoming: true }));

  log({
    type: 'started', account, username: me.username,
    store: store.filePath, cursors: cursors.filePath, reconcileSeconds,
    activeWatches: (await watches.active()).length,
  });

  let stopping = false;
  let sweeping = false;
  const sweep = async (): Promise<void> => {
    if (sweeping || stopping) return;
    sweeping = true;
    try {
      // gramjs reconnects on its own; if it gave up, reconnect here. Event
      // handlers stay registered on the same client object.
      await service.ensure();
      for (const candidate of engines) await candidate.reconcile();
    } catch (error) {
      log({ type: 'sweep_failed', error: (error as Error).message });
    } finally {
      sweeping = false;
    }
  };
  await sweep();
  const timer = setInterval(() => void sweep(), reconcileSeconds * 1000);

  const shutdown = async (): Promise<void> => {
    if (stopping) return;
    stopping = true;
    clearInterval(timer);
    await service.disconnect();
    log({ type: 'stopped' });
    process.exit(0);
  };
  process.once('SIGINT', () => void shutdown());
  process.once('SIGTERM', () => void shutdown());
}

main().catch((error) => {
  log({ type: 'fatal', error: (error as Error).message });
  process.exit(1);
});
