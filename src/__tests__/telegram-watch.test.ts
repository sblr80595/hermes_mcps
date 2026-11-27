import { createHmac } from 'node:crypto';
import { mkdtemp, readFile, stat } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { CallToolResult } from '@modelcontextprotocol/sdk/types.js';
import { WatchStore } from '../watch/store.js';
import { ChatWatch } from '../watch/types.js';
import { TelegramCursorStore } from '../telegram/watch/cursors.js';
import {
  CachedWatchList, matchesTelegramWatch, TelegramWatchEngine, WakeOutcome, WatchMessage,
} from '../telegram/watch/engine.js';
import { buildTelegramWakePayload, wakeTelegramWatch } from '../telegram/watch/wake.js';
import { registerTelegramWatchTools } from '../telegram/tools/watches.js';
import { TelegramService } from '../telegram/service.js';

const ACCOUNT = '1000';
const origin = { platform: 'telegram', chatId: 'hermes-home', chatType: 'dm' };
const CREATED = '2026-11-27T10:00:00.000Z';
const createdSec = Math.floor(Date.parse(CREATED) / 1000);

function watch(over: Partial<ChatWatch> = {}): ChatWatch {
  return {
    id: 'w1', session: ACCOUNT, chatId: '42', objective: 'get the invoice', allowedSenders: [],
    permissions: [], origin, wakeUrl: 'http://hermes/webhooks/tg', wakeSecret: 'route-secret',
    status: 'active', createdAt: CREATED, updatedAt: CREATED, ...over,
  };
}

function msg(id: number, over: Partial<WatchMessage> = {}): WatchMessage {
  return { chatId: '42', messageId: id, date: createdSec + id, out: false, senderId: '42', text: `m${id}`, ...over };
}

describe('matchesTelegramWatch', () => {
  it('matches an incoming message in the watched chat', () => {
    expect(matchesTelegramWatch(watch(), ACCOUNT, msg(1))).toBe(true);
  });
  it('rejects outgoing, other chats, other accounts, pre-watch history', () => {
    expect(matchesTelegramWatch(watch(), ACCOUNT, msg(1, { out: true }))).toBe(false);
    expect(matchesTelegramWatch(watch(), ACCOUNT, msg(1, { chatId: '43' }))).toBe(false);
    expect(matchesTelegramWatch(watch(), '2000', msg(1))).toBe(false);
    expect(matchesTelegramWatch(watch(), ACCOUNT, msg(1, { date: createdSec - 5 }))).toBe(false);
  });
  it('enforces allowedSenders, expiry and closed status', () => {
    const group = watch({ chatId: '-100777', allowedSenders: ['55'] });
    expect(matchesTelegramWatch(group, ACCOUNT, msg(1, { chatId: '-100777', senderId: '55' }))).toBe(true);
    expect(matchesTelegramWatch(group, ACCOUNT, msg(1, { chatId: '-100777', senderId: '66' }))).toBe(false);
    expect(matchesTelegramWatch(watch({ expiresAt: '2000-01-01T00:00:00Z' }), ACCOUNT, msg(1))).toBe(false);
    expect(matchesTelegramWatch(watch({ status: 'closed' }), ACCOUNT, msg(1))).toBe(false);
  });
});

function engineWith(options: {
  watches?: ChatWatch[];
  history?: WatchMessage[];
  wake?: (w: ChatWatch, m: WatchMessage) => Promise<WakeOutcome>;
}) {
  let watches = options.watches ?? [watch()];
  const history = options.history ?? [];
  const cursors = TelegramCursorStore.memory();
  const woken: number[] = [];
  const wake = vi.fn(options.wake ?? (async (_w: ChatWatch, m: WatchMessage) => {
    woken.push(m.messageId);
    return { ok: true, status: 202 };
  }));
  const fetchAfter = vi.fn(async (_chat: string, minId: number) =>
    (minId > 0 ? history.filter((m) => m.messageId > minId) : history.slice(-50)));
  const engine = new TelegramWatchEngine({
    account: ACCOUNT,
    listWatches: async () => watches,
    cursors, fetchAfter, wake, log: () => undefined,
  });
  return { engine, cursors, woken, wake, fetchAfter, history, setWatches: (w: ChatWatch[]) => { watches = w; } };
}

describe('TelegramWatchEngine', () => {
  it('seeds a new watch from history, skipping pre-watch messages, then delivers live', async () => {
    const old = msg(1, { date: createdSec - 60 });
    const t = engineWith({ history: [old, msg(2)] });
    await t.engine.reconcile();
    expect(t.woken).toEqual([2]);
    expect(t.cursors.get('w1')).toBe(2);

    t.history.push(msg(3));
    await t.engine.onMessage(msg(3));
    expect(t.woken).toEqual([2, 3]);
    expect(t.fetchAfter).toHaveBeenCalledTimes(1); // live path needs no fetch once seeded
  });

  it('routes the first live message of an unseeded watch through catch-up', async () => {
    const t = engineWith({ history: [msg(5)] });
    await t.engine.onMessage(msg(5));
    expect(t.woken).toEqual([5]);
    expect(t.fetchAfter).toHaveBeenCalledWith('42', 0);
  });

  it('wakes once per message even when live and catch-up overlap', async () => {
    const t = engineWith({ history: [msg(1)] });
    await t.engine.reconcile();
    await t.engine.onMessage(msg(1));
    await t.engine.reconcile();
    expect(t.woken).toEqual([1]);
  });

  it('ignores outgoing and other-sender messages but advances past them', async () => {
    const t = engineWith({ watches: [watch({ allowedSenders: ['42'] })], history: [msg(1)] });
    await t.engine.reconcile();
    await t.engine.onMessage(msg(2, { out: true }));
    await t.engine.onMessage(msg(3, { senderId: '99' }));
    expect(t.woken).toEqual([1]);
    expect(t.cursors.get('w1')).toBe(3);
  });

  it('blocks after a failed wake and redelivers in order once Hermes recovers', async () => {
    let healthy = true;
    const woken: number[] = [];
    const t = engineWith({
      history: [msg(1)],
      wake: async (_w, m) => {
        if (!healthy) return { ok: false, status: 503 };
        woken.push(m.messageId);
        return { ok: true, status: 202 };
      },
    });
    await t.engine.reconcile();
    healthy = false;
    t.history.push(msg(2));
    await t.engine.onMessage(msg(2));
    t.history.push(msg(3));
    await t.engine.onMessage(msg(3)); // must not skip past the failed #2
    expect(t.cursors.get('w1')).toBe(1);
    healthy = true;
    await t.engine.reconcile();
    expect(woken).toEqual([1, 2, 3]);
    expect(t.cursors.get('w1')).toBe(3);
  });

  it('stops delivering a batch when the watch is closed mid-flight', async () => {
    const t = engineWith({ history: [msg(1), msg(2)] });
    t.wake.mockImplementationOnce(async (_w, m) => {
      t.woken.push(m.messageId);
      t.setWatches([]);
      return { ok: true, status: 202 };
    });
    await t.engine.reconcile();
    expect(t.woken).toEqual([1]);
  });

  it('reports watched chats for the cheap pre-filter', async () => {
    const t = engineWith({});
    expect(await t.engine.isWatched('42')).toBe(true);
    expect(await t.engine.isWatched('43')).toBe(false);
  });
});

describe('TelegramCursorStore', () => {
  it('persists monotonic cursors privately and prunes closed watches', async () => {
    const dir = await mkdtemp(join(tmpdir(), 'tg-cursors-'));
    const path = join(dir, 'cursors.json');
    const cursors = await TelegramCursorStore.load(path);
    await cursors.advance('a', 5);
    await cursors.advance('a', 3);
    await cursors.advance('b', 1);
    await cursors.prune(['a']);
    const reloaded = await TelegramCursorStore.load(path);
    expect(reloaded.get('a')).toBe(5);
    expect(reloaded.get('b')).toBeUndefined();
    expect((await stat(path)).mode & 0o077).toBe(0);
    expect(JSON.parse(await readFile(path, 'utf8')).version).toBe(1);
  });
});

describe('CachedWatchList', () => {
  it('returns only this account’s active watches and picks up new ones', async () => {
    const dir = await mkdtemp(join(tmpdir(), 'tg-watch-cache-'));
    const store = new WatchStore(join(dir, 'w.json'));
    const list = new CachedWatchList(store, ACCOUNT);
    expect(await list.active()).toEqual([]);
    const base = { objective: 'x', origin, wakeUrl: 'http://h/x', wakeSecret: 's' };
    await store.create({ ...base, session: ACCOUNT, chatId: '42' });
    await store.create({ ...base, session: '2000', chatId: '42' });
    expect((await list.active()).map((w) => w.session)).toEqual([ACCOUNT]);
  });
});

describe('Telegram wake', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('omits the secret and carries close control + message details', () => {
    const payload = buildTelegramWakePayload(watch(), msg(7, { senderName: 'Dana', media: { type: 'voice' } }));
    const text = JSON.stringify(payload);
    expect(text).not.toContain('route-secret');
    expect(payload.event_type).toBe('telegram.chat_watch.message');
    expect(payload).toMatchObject({
      watch_control: { closeTool: 'tg_close_chat_watch', closeArgs: { watchId: 'w1' } },
      telegram: { chatId: '42', senderName: 'Dana', message: { id: 7, text: 'm7' } },
    });
    expect(text).toContain('tg_transcribe_message');
  });

  it('signs with Hermes V2 HMAC and a stable request id', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response('ok', { status: 202 }));
    vi.stubGlobal('fetch', fetchMock);
    const outcome = await wakeTelegramWatch(watch(), msg(7));
    expect(outcome).toEqual({ ok: true, status: 202 });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('http://hermes/webhooks/tg');
    const headers = init.headers as Record<string, string>;
    expect(headers['X-Request-ID']).toBe('w1:42:7');
    const expected = createHmac('sha256', 'route-secret')
      .update(`${headers['X-Webhook-Timestamp']}.`).update(init.body as Buffer).digest('hex');
    expect(headers['X-Webhook-Signature-V2']).toBe(expected);
  });
});

type Handler = (args: Record<string, unknown>) => Promise<CallToolResult>;

function captureWatchTools(service: Partial<Record<keyof TelegramService, unknown>>, store: WatchStore): Map<string, Handler> {
  const tools = new Map<string, Handler>();
  const server = {
    registerTool: (name: string, _meta: unknown, handler: Handler) => tools.set(name, handler),
  } as unknown as McpServer;
  registerTelegramWatchTools(server, service as unknown as TelegramService, store);
  return tools;
}

function textOf(result: CallToolResult): string {
  const item = result.content[0];
  if (item.type !== 'text') throw new Error('expected text');
  return item.text;
}

describe('Telegram watch MCP tools', () => {
  const base = { objective: 'get the invoice', allowedSenders: [], permissions: ['reply'], wakeUrl: 'http://hermes/x', wakeSecret: 's3cret', _hermesOrigin: origin };
  const service = () => ({
    me: vi.fn().mockResolvedValue({ id: { toString: () => ACCOUNT } }),
    peerId: vi.fn(async (chat: string) => (chat === '@dana' ? '42' : chat)),
    sendText: vi.fn().mockResolvedValue({ id: 9, date: createdSec }),
  });

  it('pins the watch to the account and the canonical chat id, never leaking the secret', async () => {
    const store = new WatchStore(join(await mkdtemp(join(tmpdir(), 'tg-tools-')), 'w.json'));
    const tools = captureWatchTools(service(), store);
    const text = textOf(await tools.get('tg_watch_chat')!({ ...base, chat: '@dana' }));
    expect(text).not.toContain('s3cret');
    const [created] = await store.list();
    expect(created).toMatchObject({ session: ACCOUNT, chatId: '42' });
  });

  it('closes the new watch when the send fails', async () => {
    const store = new WatchStore(join(await mkdtemp(join(tmpdir(), 'tg-tools-')), 'w.json'));
    const svc = service();
    svc.sendText.mockRejectedValue(new Error('PEER_FLOOD'));
    const tools = captureWatchTools(svc, store);
    const result = await tools.get('tg_send_text_and_watch')!({ ...base, chat: '@dana', text: 'hi' });
    expect(result.isError).toBe(true);
    expect(await store.list()).toEqual([]);
    expect((await store.list({ includeClosed: true }))[0].status).toBe('closed');
  });

  it('refuses to open a watch outside a Hermes gateway session', async () => {
    const store = new WatchStore(join(await mkdtemp(join(tmpdir(), 'tg-tools-')), 'w.json'));
    const tools = captureWatchTools(service(), store);
    const result = await tools.get('tg_watch_chat')!({ ...base, chat: '@dana', _hermesOrigin: undefined });
    expect(result.isError).toBe(true);
  });
});
