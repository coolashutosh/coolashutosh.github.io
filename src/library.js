// A backup branch as the viewer sees it: the decrypted catalog, thumbnails and originals.
//
// The catalog (built by tools/thumbs) lists every photo and video with the location of each
// of its blobs in the backup's pack files, so an original is rebuilt by downloading those
// packs, cutting the blobs out, decrypting and joining them. Packs, thumbnail chunks and
// catalogs are cached encrypted, keyed by content hash, so nothing ever goes stale.
import { decodeFile, decrypt, Key, openBlob, openKeyFile, ResticError, WrongPassphraseError } from './restic.js';

const CATALOG_FORMAT = 1;
const PARALLEL_DOWNLOADS = 3;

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

  constructor({ gh, cfg, cache, branch, key, catalog, backupTree, thumbsTree }) {
    Object.assign(this, { gh, cfg, cache, branch, key, catalog, backupTree, thumbsTree });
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

  static async open({ gh, cfg, cache, branch, key, backupTree, thumbsTree }) {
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
    return new Library({ gh, cfg, cache, branch, key, catalog, backupTree, thumbsTree });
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
          bytes = await this.gh.blob(this.cfg.owner, this.cfg.thumbsRepo, entry.sha);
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

  async #pack(packId, onBytes, signal) {
    if (!this.#packs.has(packId)) {
      const load = (async () => {
        let bytes = await this.cache.get('pack', packId);
        if (!bytes) {
          const file = this.#packFile(packId);
          let reported = 0;
          bytes = await this.gh.blob(this.cfg.owner, this.cfg.backupRepo, file.sha, {
            size: file.size,
            signal,
            onProgress: (loaded) => {
              onBytes(loaded - reported);
              reported = loaded;
            },
          });
          await this.cache.put('pack', packId, bytes);
        }
        return bytes;
      })();
      this.#packs.set(packId, load);
      load.finally(() => this.#packs.delete(packId)).catch(() => {});
    }
    return this.#packs.get(packId);
  }

  /** The bytes still to download to open these blobs, for progress reporting. */
  async #pending(packIds) {
    let total = 0;
    for (const packId of packIds) {
      if (!(await this.cache.has('pack', packId))) total += this.#packFile(packId).size;
    }
    return total;
  }

  /** Rebuilds an original file from its blobs; onProgress(loadedBytes, totalBytes). */
  async assemble(record, { onProgress = () => {}, signal } = {}) {
    const packIds = [...new Set(record.blobs.map(([pack]) => this.catalog.packs[pack]))];
    const total = await this.#pending(packIds);
    let loaded = 0;
    onProgress(0, total);
    const packs = new Map();
    const queue = [...packIds];
    const worker = async () => {
      while (queue.length) {
        const packId = queue.shift();
        packs.set(
          packId,
          await this.#pack(
            packId,
            (delta) => {
              loaded += delta;
              onProgress(loaded, total);
            },
            signal,
          ),
        );
      }
    };
    await Promise.all(Array.from({ length: Math.min(PARALLEL_DOWNLOADS, queue.length) }, worker));
    const parts = [];
    for (const [pack, offset, length, uncompressed, blobId] of record.blobs) {
      const bytes = packs.get(this.catalog.packs[pack]);
      parts.push(await openBlob(this.key, bytes.subarray(offset, offset + length), uncompressed, blobId));
    }
    return new Blob(parts, { type: record.mime });
  }

  dispose() {
    for (const load of this.#thumbUrls.values()) load.then((url) => URL.revokeObjectURL(url), () => {});
    this.#thumbUrls.clear();
  }
}
