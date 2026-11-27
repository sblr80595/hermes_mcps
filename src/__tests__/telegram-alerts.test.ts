import { mkdtemp, readFile, stat } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { alertMatches, alertWatch, appendAlertLog, formatAlert, parseAlertConfig } from '../telegram/alerts.js';
import { matchesTelegramWatch, WatchMessage } from '../telegram/watch/engine.js';

const liquide = {
  name: 'Liquide One',
  chat: '-1002247340492',
  include: ['new equity idea', 'exit alert', 'hit its target', '\\bexit'],
  exclude: ['live session', 'post-market'],
};

const post = (text: string, over: Partial<WatchMessage> = {}): WatchMessage => ({
  chatId: '-1002247340492', messageId: 1778, date: 1_795_700_000, out: false, text, ...over,
});

describe('alertMatches', () => {
  it('alerts on trade posts and skips the rest', () => {
    expect(alertMatches(liquide, '🚨 New Equity Idea Posted on Liquide App\n\nPotential Returns: 6.3%')).toBe(true);
    expect(alertMatches(liquide, '🎉 Congratulations! ACE Has Hit Its Target')).toBe(true);
    expect(alertMatches(liquide, 'We have exited the NIFTY trade early')).toBe(true);
    expect(alertMatches(liquide, '🔴 LIVE SESSION\nDear Traders')).toBe(false);
    expect(alertMatches(liquide, 'POST-MARKET SUMMARY – 26 NOVEMBER')).toBe(false);
    expect(alertMatches(liquide, undefined)).toBe(false);
  });
  it('exclude wins over include; empty include means every post', () => {
    expect(alertMatches(liquide, 'LIVE SESSION: exit alert discussion')).toBe(false);
    expect(alertMatches({ name: 'all', chat: '1' }, 'anything')).toBe(true);
  });
});

describe('formatAlert', () => {
  it('puts a header with the channel name above the original text', () => {
    const text = formatAlert(liquide, post('🚨 New Equity Idea\nhttps://liquide.life/trades/recommendations'), 1_795_700_030_000);
    expect(text.split('\n')[0]).toMatch(/^🔔 Liquide One · \d\d:\d\d$/);
    expect(text).toContain('https://liquide.life/trades/recommendations');
  });
  it('marks posts delivered late (after the Mac slept) as delayed', () => {
    expect(formatAlert(liquide, post('x'), 1_795_700_000_000 + 3_600_000)).toContain('⏱ delayed');
  });
});

describe('parseAlertConfig', () => {
  it('fills defaults and rejects bad regexes or missing fields', () => {
    const config = parseAlertConfig({ since: '2026-11-27T00:00:00Z', rules: [liquide] });
    expect(config).toMatchObject({ target: 'me', reminder: true });
    expect(() => parseAlertConfig({ since: '2026-11-27T00:00:00Z', rules: [{ ...liquide, include: ['('] }] })).toThrow();
    expect(() => parseAlertConfig({ rules: [liquide] })).toThrow(/since/);
    expect(() => parseAlertConfig({ since: '2026-11-27T00:00:00Z', rules: [] })).toThrow(/rules/);
  });
});

describe('alertWatch', () => {
  it('matches channel posts after "since" through the shared watch matcher', () => {
    const since = new Date(1_795_699_000 * 1000).toISOString();
    const watch = alertWatch(liquide, '-1002247340492', '554', since);
    expect(matchesTelegramWatch(watch, '554', post('x'))).toBe(true);
    expect(matchesTelegramWatch(watch, '554', post('x', { date: 1_795_698_000 }))).toBe(false);
  });
});

describe('alert log', () => {
  it('expands ~ in "log" and appends one private JSON line per post', async () => {
    const config = parseAlertConfig({ since: '2026-11-27T00:00:00Z', rules: [liquide], log: '~/x.jsonl' });
    expect(config.log).not.toContain('~');
    const path = join(await mkdtemp(join(tmpdir(), 'tg-alert-log-')), 'log.jsonl');
    await appendAlertLog(path, liquide, post('EXIT TI 🚨'), true);
    await appendAlertLog(path, liquide, post('live session', { messageId: 1779 }), false);
    const lines = (await readFile(path, 'utf8')).trim().split('\n').map((line) => JSON.parse(line));
    expect(lines).toEqual([
      { id: 1778, chat: '-1002247340492', rule: 'Liquide One', ts: new Date(1_795_700_000_000).toISOString(), alerted: true, text: 'EXIT TI 🚨' },
      expect.objectContaining({ id: 1779, alerted: false }),
    ]);
    expect((await stat(path)).mode & 0o777).toBe(0o600);
  });
});
