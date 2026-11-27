import { mkdir, readFile, rename, writeFile } from 'node:fs/promises';
import { dirname } from 'node:path';

interface CursorDocument {
  version: 1;
  /** watchId → highest Telegram message id already handled (delivered or skipped). */
  cursors: Record<string, number>;
}

/**
 * Per-watch delivery cursor. Only the watch worker writes this file, so it
 * never races the MCP server's writes to the watch store.
 */
export class TelegramCursorStore {
  private chain: Promise<void> = Promise.resolve();

  private constructor(
    readonly filePath: string,
    private readonly data: Record<string, number>,
  ) {}

  static async load(filePath: string): Promise<TelegramCursorStore> {
    try {
      const parsed = JSON.parse(await readFile(filePath, 'utf8')) as CursorDocument;
      return new TelegramCursorStore(filePath, { ...(parsed.cursors ?? {}) });
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === 'ENOENT') return new TelegramCursorStore(filePath, {});
      throw new Error(`Cannot read Telegram cursor store ${filePath}: ${(error as Error).message}`);
    }
  }

  /** In-memory only store, for tests. */
  static memory(): TelegramCursorStore {
    const store = new TelegramCursorStore('', {});
    store.save = async () => undefined;
    return store;
  }

  get(watchId: string): number | undefined {
    return this.data[watchId];
  }

  async advance(watchId: string, messageId: number): Promise<void> {
    if (messageId <= (this.data[watchId] ?? -1)) return;
    this.data[watchId] = messageId;
    await this.persist();
  }

  async prune(activeWatchIds: Iterable<string>): Promise<void> {
    const keep = new Set(activeWatchIds);
    const stale = Object.keys(this.data).filter((id) => !keep.has(id));
    if (stale.length === 0) return;
    for (const id of stale) delete this.data[id];
    await this.persist();
  }

  private persist(): Promise<void> {
    const next = this.chain.then(() => this.save());
    this.chain = next.catch(() => undefined);
    return next;
  }

  private async save(): Promise<void> {
    const document: CursorDocument = { version: 1, cursors: this.data };
    await mkdir(dirname(this.filePath), { recursive: true, mode: 0o700 });
    const tmp = `${this.filePath}.${process.pid}.tmp`;
    await writeFile(tmp, `${JSON.stringify(document, null, 2)}\n`, { mode: 0o600 });
    await rename(tmp, this.filePath);
  }
}
