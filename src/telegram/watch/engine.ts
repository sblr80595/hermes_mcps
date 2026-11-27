// Delivery core of the Telegram watch worker. Pure of gramjs so it is fully
// unit-testable: the worker feeds it live NewMessage events plus periodic
// catch-up batches, and it decides what wakes Hermes exactly once, in order.

import { stat } from 'node:fs/promises';
import type { MediaSummary } from '../format.js';
import { WatchStore } from '../../watch/store.js';
import { ChatWatch } from '../../watch/types.js';
import { TelegramCursorStore } from './cursors.js';

/** Lean, serializable view of one Telegram message. */
export interface WatchMessage {
  /** Marked peer id of the chat (same form as tg_list_chats ids). */
  chatId: string;
  messageId: number;
  /** Unix seconds. */
  date: number;
  out: boolean;
  senderId?: string;
  senderName?: string;
  senderUsername?: string;
  chatName?: string;
  text?: string;
  media?: MediaSummary;
  replyToId?: number;
  forwarded?: boolean;
}

export interface WakeOutcome {
  ok: boolean;
  status: number;
  error?: string;
}

export function matchesTelegramWatch(
  watch: ChatWatch,
  account: string,
  message: WatchMessage,
  now = Date.now(),
): boolean {
  if (watch.status !== 'active') return false;
  if (watch.expiresAt && Date.parse(watch.expiresAt) <= now) return false;
  if (watch.session !== account || watch.chatId !== message.chatId) return false;
  if (message.out) return false;
  // Messages that predate the watch are history, not replies.
  if (message.date < Math.floor(Date.parse(watch.createdAt) / 1000)) return false;
  if (watch.allowedSenders.length > 0) {
    if (!message.senderId || !watch.allowedSenders.includes(message.senderId)) return false;
  }
  return true;
}

/**
 * Active watches of one account, re-read only when the store file changes.
 * The worker sees every incoming message on the account (busy groups,
 * channels), so it must not parse the store per message.
 */
export class CachedWatchList {
  private mtimeMs = -1;
  private watches: ChatWatch[] = [];

  constructor(private readonly store: WatchStore, private readonly account: string) {}

  async active(now = Date.now()): Promise<ChatWatch[]> {
    let mtimeMs: number;
    try {
      mtimeMs = (await stat(this.store.filePath)).mtimeMs;
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === 'ENOENT') return [];
      throw error;
    }
    if (mtimeMs !== this.mtimeMs) {
      this.watches = await this.store.list({ session: this.account });
      this.mtimeMs = mtimeMs;
    }
    return this.watches.filter(
      (watch) => watch.status === 'active' && (!watch.expiresAt || Date.parse(watch.expiresAt) > now),
    );
  }
}

export interface EngineDeps {
  account: string;
  /** Active watches for this account. */
  listWatches(): Promise<ChatWatch[]>;
  cursors: TelegramCursorStore;
  /** Messages with id > minId, oldest first; minId=0 means "latest batch". */
  fetchAfter(chatId: string, minId: number): Promise<WatchMessage[]>;
  wake(watch: ChatWatch, message: WatchMessage): Promise<WakeOutcome>;
  log?(entry: Record<string, unknown>): void;
}

export class TelegramWatchEngine {
  /** Per-watch serialization: one slow Hermes wake never delays other chats. */
  private readonly chains = new Map<string, Promise<void>>();
  /** Watches whose last wake failed; they recover through catch-up, in order. */
  private readonly blocked = new Set<string>();

  constructor(private readonly deps: EngineDeps) {}

  /** Cheap pre-filter so the worker only enriches messages someone watches. */
  async isWatched(chatId: string): Promise<boolean> {
    return (await this.deps.listWatches()).some((watch) => watch.chatId === chatId);
  }

  /** A live NewMessage event. */
  async onMessage(message: WatchMessage): Promise<void> {
    if (message.out) return;
    const watches = (await this.deps.listWatches()).filter((watch) => watch.chatId === message.chatId);
    await Promise.all(watches.map((watch) => this.enqueue(watch.id, async () => {
      // A new watch has no cursor yet, and a blocked one has a gap: both go
      // through catch-up, which also covers this live message.
      if (this.blocked.has(watch.id) || this.deps.cursors.get(watch.id) === undefined) {
        await this.catchUp(watch);
        return;
      }
      await this.deliver(watch, message);
    })));
  }

  /** Periodic/initial sweep: recovers anything missed while disconnected or after failed wakes. */
  async reconcile(): Promise<void> {
    const watches = await this.deps.listWatches();
    await this.deps.cursors.prune(watches.map((watch) => watch.id));
    await Promise.all(watches.map((watch) => this.enqueue(watch.id, () => this.catchUp(watch))));
  }

  private enqueue(watchId: string, task: () => Promise<void>): Promise<void> {
    const previous = this.chains.get(watchId) ?? Promise.resolve();
    const next = previous.then(task).catch((error) => {
      this.log({ type: 'watch_error', watchId, error: (error as Error).message });
    });
    this.chains.set(watchId, next);
    void next.finally(() => {
      if (this.chains.get(watchId) === next) this.chains.delete(watchId);
    });
    return next;
  }

  private async catchUp(watch: ChatWatch): Promise<void> {
    const cursor = this.deps.cursors.get(watch.id) ?? 0;
    let messages: WatchMessage[];
    try {
      messages = await this.deps.fetchAfter(watch.chatId, cursor);
    } catch (error) {
      this.log({ type: 'catch_up_failed', watchId: watch.id, chatId: watch.chatId, error: (error as Error).message });
      return;
    }
    for (const message of messages) {
      if (!(await this.deliver(watch, message))) return; // stays blocked; retried next sweep
    }
    this.blocked.delete(watch.id);
  }

  /** Returns false when delivery must stop here (wake failed or watch closed meanwhile). */
  private async deliver(watch: ChatWatch, message: WatchMessage): Promise<boolean> {
    const cursor = this.deps.cursors.get(watch.id);
    if (cursor !== undefined && message.messageId <= cursor) return true; // already handled
    if (!matchesTelegramWatch(watch, this.deps.account, message)) {
      await this.deps.cursors.advance(watch.id, message.messageId);
      return true;
    }
    // A watch can be closed while a batch is in flight: re-check right before waking.
    if (!(await this.deps.listWatches()).some((candidate) => candidate.id === watch.id)) return false;

    let outcome: WakeOutcome;
    try {
      outcome = await this.deps.wake(watch, message);
    } catch (error) {
      outcome = { ok: false, status: 0, error: (error as Error).message };
    }
    this.log({
      type: 'wake_outcome', watchId: watch.id, chatId: message.chatId, messageId: message.messageId,
      latencyMs: Date.now() - message.date * 1000, ...outcome,
    });
    if (!outcome.ok) {
      this.blocked.add(watch.id);
      return false;
    }
    await this.deps.cursors.advance(watch.id, message.messageId);
    return true;
  }

  private log(entry: Record<string, unknown>): void {
    (this.deps.log ?? ((value) => console.error(JSON.stringify(value))))(entry);
  }
}
