// A backup branch as the viewer sees it: the decrypted catalog, thumbnails and originals.
//
// The catalog (built by tools/thumbs) lists every photo and video with the location of each
// of its blobs in the backup's pack files, so an original is rebuilt by downloading those
// packs, cutting the blobs out, decrypting and joining them. Packs, thumbnail chunks and
// catalogs are cached encrypted, keyed by content hash, so nothing ever goes stale.
import { decodeFile, decrypt, Key, openBlob, openKeyFile, ResticError, WrongPassphraseError } from './restic.js';

const CATALOG_FORMAT = 1;
const PARALLEL_DOWNLOADS = 3;
const CANCEL_GRACE_MS = 1000;

function abortError() {
  return new DOMException('The download was cancelled.', 'AbortError');
}

/** Resolves with the promise, or rejects as soon as the signal aborts (the promise keeps running). */
function whenNotAborted(promise, signal) {
  if (!signal) return promise;
  if (signal.aborted) return Promise.reject(abortError());
  return new Promise((resolve, reject) => {
    const onAbort = () => reject(abortError());
    signal.addEventListener('abort', onAbort, { once: true });
    promise.then(resolve, reject).finally(() => signal.removeEventListener('abort', onAbort));
  });
}

/** Backup branches that have thumbnails: [{ name, size }]. */
export async function listBranches(gh, cfg) {
  const files = await gh.tree(cfg.owner, cfg.thumbsRepo, cfg.thumbsBranch);
  const branches = [];
  for (const [path, file] of files) {
    const match = /^(.+)\/catalog\.bin$/.exec(path);
    if (match) branches.push({ name: match[1], size: file.size });
  }
  return branches.sort((a, b) => a.name.localeCompare(b.name));
}

/** Tries the passphrase against each of the branch's restic key files; resolves the master key. */
export async function unlockBranch(gh, cfg, branch, passphrase, onProgress = () => {}) {
  const tree = await gh.tree(cfg.owner, cfg.backupRepo, branch);
  const keys = [...tree].filter(([path]) => path.startsWith('keys/'));
  if (!keys.length) throw new ResticError('This branch has no restic keys.');
  const decoder = new TextDecoder();
  for (const [index, [, file]] of keys.entries()) {
    const doc = JSON.parse(decoder.decode(await gh.blob(cfg.owner, cfg.backupRepo, file.sha)));
    try {
      const key = await openKeyFile(doc, passphrase, (p) => onProgress((index + p) / keys.length));
      return { key, tree };
    } catch (err) {
      if (!(err instanceof WrongPassphraseError)) throw err;
    }
  }
  throw new WrongPassphraseError('That passphrase does not unlock this backup.');
}

function monthKey(taken) {
  if (!taken) return 'unknown';
  const date = new Date(taken * 1000);
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}`;
}

export class Library {
  #thumbUrls = new Map();
  #chunks = new Map();
  #packs = new Map();
  // Aborted by dispose(): stops every download this library started.
  #lifetime = new AbortController();

  constructor({ gh, cfg, cache, branch, key, catalog, backupTree, thumbsTree, cancelGraceMs = CANCEL_GRACE_MS }) {
    Object.assign(this, { gh, cfg, cache, branch, key, catalog, backupTree, thumbsTree, cancelGraceMs });
    this.title = catalog.title || branch;
    this.albums = catalog.albums ?? [];
    this.items = catalog.items.map((item, index) => ({
      ...item,
      index,
      month: monthKey(item.taken),
      albumNames: (item.albums ?? []).map((i) => this.albums[i]).filter(Boolean),
    }));
    this.byId = new Map(this.items.map((item) => [item.id, item]));
  }

  static async open({ gh, cfg, cache, branch, key, backupTree, thumbsTree, cancelGraceMs }) {
    thumbsTree ??= await gh.tree(cfg.owner, cfg.thumbsRepo, cfg.thumbsBranch);
    const entry = thumbsTree.get(`${branch}/catalog.bin`);
    if (!entry) throw new ResticError(`There are no thumbnails for ${branch} yet.`);
    let sealed = await cache.get('meta', entry.sha);
    if (!sealed) {
      sealed = await gh.blob(cfg.owner, cfg.thumbsRepo, entry.sha);
      await cache.put('meta', entry.sha, sealed);
    }
    let catalog;
    try {
      catalog = decodeFile(await decrypt(key, sealed));
    } catch (err) {
      throw new ResticError(`The thumbnails of ${branch} were made with a different key; rebuild them. (${err.message})`);
    }
    if (catalog?.format !== CATALOG_FORMAT || !Array.isArray(catalog.items)) {
      throw new ResticError('The thumbnails were made by a newer builder than this viewer understands.');
    }
    backupTree ??= await gh.tree(cfg.owner, cfg.backupRepo, branch);
    return new Library({ gh, cfg, cache, branch, key, catalog, backupTree, thumbsTree, cancelGraceMs });
  }

  static restoreKey(json) {
    return Key.fromJSON(json);
  }

  async #chunk(index) {
    if (!this.#chunks.has(index)) {
      const load = (async () => {
        const name = this.catalog.chunks[index];
        const entry = this.thumbsTree.get(`${this.branch}/chunks/${name}`);
        if (!entry) throw new ResticError(`thumbnail file ${name} is missing`);
        let bytes = await this.cache.get('thumbs', entry.sha);
        if (!bytes) {
          bytes = await this.gh.blob(this.cfg.owner, this.cfg.thumbsRepo, entry.sha, { signal: this.#lifetime.signal });
          await this.cache.put('thumbs', entry.sha, bytes);
        }
        return bytes;
      })();
      this.#chunks.set(index, load);
      load.catch(() => this.#chunks.delete(index));
    }
    return this.#chunks.get(index);
  }

  /** An object URL for the item's thumbnail, or null when it has none. */
  async thumbnailUrl(item) {
    if (!item.thumb) return null;
    if (!this.#thumbUrls.has(item.id)) {
      const load = (async () => {
        const [chunk, offset, length] = item.thumb;
        const bytes = await this.#chunk(chunk);
        const plain = await decrypt(this.key, bytes.subarray(offset, offset + length));
        return URL.createObjectURL(new Blob([plain], { type: 'image/webp' }));
      })();
      this.#thumbUrls.set(item.id, load);
      load.catch(() => this.#thumbUrls.delete(item.id));
    }
    return this.#thumbUrls.get(item.id);
  }

  #packFile(packId) {
    const file = this.backupTree.get(`data/${packId.slice(0, 2)}/${packId}`);
    if (!file) throw new ResticError(`pack ${packId.slice(0, 12)} is missing from the backup`);
    return file;
  }

  /**
   * A pack's bytes. Concurrent callers share one download; it is cancelled only when every
   * caller waiting for it has given up, so stepping to a neighbour in the same pack keeps it.
   */
  async #pack(packId, onBytes, signal) {
    let download = this.#packs.get(packId);
    if (!download) {
      const controller = new AbortController();
      const stop = () => controller.abort();
      this.#lifetime.signal.addEventListener('abort', stop, { once: true });
      const listeners = new Set();
      const promise = (async () => {
        let bytes = await this.cache.get('pack', packId);
        if (!bytes) {
          const file = this.#packFile(packId);
          bytes = await this.gh.blob(this.cfg.owner, this.cfg.backupRepo, file.sha, {
            size: file.size,
            signal: controller.signal,
            onProgress: (loaded) => {
              for (const listener of listeners) listener(loaded);
            },
          });
          await this.cache.put('pack', packId, bytes);
        }
        return bytes;
      })();
      download = { promise, controller, listeners, waiters: 0 };
      this.#packs.set(packId, download);
      const current = download;
      promise
        .finally(() => {
          this.#lifetime.signal.removeEventListener('abort', stop);
          if (this.#packs.get(packId) === current) this.#packs.delete(packId);
        })
        .catch(() => {});
    }
    let reported = 0;
    const listener = (loaded) => {
      onBytes(loaded - reported);
      reported = loaded;
    };
    download.listeners.add(listener);
    download.waiters += 1;
    try {
      return await whenNotAborted(download.promise, signal);
    } finally {
      download.listeners.delete(listener);
      download.waiters -= 1;
      if (download.waiters === 0) {
        // Give a caller that is about to ask for the same pack a moment to join before cancelling.
        const idle = download;
        setTimeout(() => {
          if (idle.waiters === 0) idle.controller.abort();
        }, this.cancelGraceMs);
      }
    }
  }

  /** The bytes still to download to open these blobs, for progress reporting. */
  async #pending(packIds) {
    let total = 0;
    for (const packId of packIds) {
      if (!(await this.cache.has('pack', packId))) total += this.#packFile(packId).size;
    }
    return total;
  }

  /**
   * Rebuilds an original file from its blobs; onProgress(loadedBytes, totalBytes).
   * Each pack's blobs are decrypted as soon as it arrives and handed to the browser's blob
   * storage, so a long video never sits in memory as packs and plaintext at once. The first
   * failure stops the other downloads.
   */
  async assemble(record, { onProgress = () => {}, signal } = {}) {
    const wanted = new Map(); // pack id -> [[part index, offset, length, uncompressed, blob id]]
    record.blobs.forEach(([pack, offset, length, uncompressed, blobId], part) => {
      const packId = this.catalog.packs[pack];
      if (!wanted.has(packId)) wanted.set(packId, []);
      wanted.get(packId).push([part, offset, length, uncompressed, blobId]);
    });
    const run = new AbortController();
    const cancel = () => run.abort();
    signal?.addEventListener('abort', cancel, { once: true });
    if (signal?.aborted) run.abort();
    try {
      const total = await this.#pending(wanted.keys());
      let loaded = 0;
      onProgress(0, total);
      const parts = new Array(record.blobs.length);
      const queue = [...wanted.keys()];
      const worker = async () => {
        while (queue.length && !run.signal.aborted) {
          const packId = queue.shift();
          const bytes = await this.#pack(
            packId,
            (delta) => {
              loaded += delta;
              onProgress(loaded, total);
            },
            run.signal,
          );
          for (const [part, offset, length, uncompressed, blobId] of wanted.get(packId)) {
            const plain = await openBlob(this.key, bytes.subarray(offset, offset + length), uncompressed, blobId);
            parts[part] = new Blob([plain]);
          }
        }
      };
      let failure = null;
      await Promise.all(
        Array.from({ length: Math.min(PARALLEL_DOWNLOADS, queue.length) }, () =>
          worker().catch((err) => {
            failure ??= err; // the first error; the others are the aborts it caused
            run.abort();
          }),
        ),
      );
      if (signal?.aborted) throw abortError();
      if (failure) throw failure;
      return new Blob(parts, { type: record.mime });
    } finally {
      signal?.removeEventListener('abort', cancel);
    }
  }

  dispose() {
    this.#lifetime.abort();
    for (const load of this.#thumbUrls.values()) load.then((url) => URL.revokeObjectURL(url), () => {});
    this.#thumbUrls.clear();
  }
}
