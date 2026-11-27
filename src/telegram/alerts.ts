// Channel alerts: forward selected posts from chosen chats/channels into a
// target chat (default: Saved Messages) as soon as they are posted. Runs inside
// the watch worker and reuses the watch engine, so alerts get the same
// per-chat cursor, in-order delivery and catch-up after downtime as watches.
//
// Configured by a JSON file (TELEGRAM_ALERTS_CONFIG), e.g.:
// {
//   "since": "2026-11-27T00:00:00Z",          // ignore posts older than this
//   "target": "me",                           // where alerts are sent
//   "reminder": true,                         // send as a reminder so the phone notifies
//   "log": "~/.hermes/telegram-alerts.jsonl",  // optional: every post in these chats, raw
//   "rules": [
//     { "name": "Liquide One", "chat": "-1002247340492",
//       "include": ["new equity idea", "exit alert"], "exclude": ["live session"] }
//   ]
// }

import { appendFile, readFile } from 'node:fs/promises';
import { expandHome } from './watch/config.js';
import { ChatWatch } from '../watch/types.js';
import { WatchMessage } from './watch/engine.js';

export interface AlertRule {
  /** Label shown in the alert header. */
  name: string;
  /** Chat id/@username of the channel or chat to monitor. */
  chat: string;
  /** Case-insensitive regexes; a post must match at least one. Empty = every post. */
  include?: string[];
  /** Case-insensitive regexes; a matching post is skipped even if included. */
  exclude?: string[];
}

export interface AlertConfig {
  since: string;
  target: string;
  /** Saved Messages never notifies for your own messages; a reminder does. */
  reminder: boolean;
  rules: AlertRule[];
  /** Optional JSONL file receiving every post from the alert chats (alerted or not). */
  log?: string;
}

export interface AlertLogEntry {
  id: number;
  chat: string;
  rule: string;
  ts: string;
  alerted: boolean;
  text: string;
}

/** Posts older than this when delivered (e.g. after the Mac slept) are marked delayed. */
const DELAYED_AFTER_SECONDS = 120;
/** Telegram fires a "reminder" notification for scheduled Saved Messages. */
export const REMINDER_DELAY_SECONDS = 10;
const MAX_ALERT_CHARS = 4000;

export async function loadAlertConfig(path: string): Promise<AlertConfig | undefined> {
  let raw: string;
  try {
    raw = await readFile(path, 'utf8');
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return undefined;
    throw error;
  }
  return parseAlertConfig(JSON.parse(raw));
}

export function parseAlertConfig(value: unknown): AlertConfig {
  const input = value as Partial<AlertConfig>;
  if (!input || !Array.isArray(input.rules) || input.rules.length === 0) {
    throw new Error('Alert config needs a non-empty "rules" array');
  }
  if (!input.since || !Number.isFinite(Date.parse(input.since))) {
    throw new Error('Alert config needs "since" as an ISO-8601 date/time');
  }
  const rules = input.rules.map((rule, index) => {
    if (!rule?.chat || !rule.name) throw new Error(`Alert rule ${index} needs "name" and "chat"`);
    // Validate regexes up front so a typo fails at startup, not on the next post.
    for (const pattern of [...(rule.include ?? []), ...(rule.exclude ?? [])]) new RegExp(pattern, 'i');
    return { name: rule.name, chat: String(rule.chat), include: rule.include ?? [], exclude: rule.exclude ?? [] };
  });
  return {
    since: input.since, target: input.target || 'me', reminder: input.reminder ?? true, rules,
    ...(input.log ? { log: expandHome(String(input.log)) } : {}),
  };
}

export function alertMatches(rule: AlertRule, text: string | undefined): boolean {
  const body = text ?? '';
  const test = (pattern: string) => new RegExp(pattern, 'i').test(body);
  if ((rule.exclude ?? []).some(test)) return false;
  const include = rule.include ?? [];
  return include.length === 0 || include.some(test);
}

export function formatAlert(rule: AlertRule, message: WatchMessage, now = Date.now()): string {
  const posted = new Date(message.date * 1000);
  const time = posted.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', hour12: false });
  const ageSeconds = Math.round(now / 1000 - message.date);
  const delayed = ageSeconds > DELAYED_AFTER_SECONDS
    ? ` · ⏱ delayed, posted ${posted.toLocaleString('en-IN', { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', hour12: false })}`
    : '';
  const header = `🔔 ${rule.name} · ${time}${delayed}`;
  const body = message.text?.trim() || (message.media ? `[${message.media.type}]` : '(no text)');
  const text = `${header}\n\n${body}`;
  return text.length > MAX_ALERT_CHARS ? `${text.slice(0, MAX_ALERT_CHARS - 1)}…` : text;
}

/**
 * One synthetic watch per rule so the watch engine handles cursors and
 * catch-up. `chatId` must already be the canonical marked peer id.
 */
export function alertWatch(rule: AlertRule, chatId: string, account: string, since: string): ChatWatch {
  return {
    id: `alert:${chatId}`,
    session: account,
    chatId,
    objective: `alert: ${rule.name}`,
    allowedSenders: [],
    permissions: [],
    origin: { platform: 'telegram-alerts', chatId: 'saved-messages', chatType: 'dm' },
    wakeUrl: 'internal:alert',
    wakeSecret: '',
    status: 'active',
    createdAt: since,
    updatedAt: since,
  };
}

/** Append one post to the alert log (JSONL, mode 0600). Readers dedupe by chat+id. */
export async function appendAlertLog(path: string, rule: AlertRule, message: WatchMessage, alerted: boolean): Promise<void> {
  const entry: AlertLogEntry = {
    id: message.messageId, chat: message.chatId, rule: rule.name,
    ts: new Date(message.date * 1000).toISOString(), alerted, text: message.text ?? '',
  };
  await appendFile(path, `${JSON.stringify(entry)}\n`, { encoding: 'utf8', mode: 0o600 });
}
