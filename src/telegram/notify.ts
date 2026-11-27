#!/usr/bin/env node

// Send stdin as a plain message to a Telegram chat (default: Saved Messages),
// as a reminder so the phone notifies. For scripts such as the daily
// paper-trading report:  some-report | node dist/telegram/notify.js [chat]

import { TelegramService } from './service.js';
import { REMINDER_DELAY_SECONDS } from './alerts.js';

async function readStdin(): Promise<string> {
  const chunks: Buffer[] = [];
  for await (const chunk of process.stdin) chunks.push(chunk as Buffer);
  return Buffer.concat(chunks).toString('utf8').trim();
}

async function main(): Promise<void> {
  const apiId = Number(process.env.TELEGRAM_API_ID);
  const apiHash = process.env.TELEGRAM_API_HASH;
  const session = process.env.TELEGRAM_SESSION;
  if (!apiId || !apiHash || !session) throw new Error('TELEGRAM_API_ID, TELEGRAM_API_HASH and TELEGRAM_SESSION are required');
  const text = await readStdin();
  if (!text) return;
  const service = new TelegramService({ apiId, apiHash, session });
  try {
    // Telegram caps a message at 4096 characters.
    for (let i = 0; i < text.length; i += 4000) {
      await service.sendPlain(process.argv[2] || 'me', text.slice(i, i + 4000), { reminderInSeconds: REMINDER_DELAY_SECONDS });
    }
  } finally {
    await service.disconnect();
  }
}

main().then(() => process.exit(0), (error) => {
  console.error(`notify failed: ${(error as Error).message}`);
  process.exit(1);
});
