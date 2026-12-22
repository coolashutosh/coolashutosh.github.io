// Keeps downloaded ciphertext (catalogs, thumbnail chunks, packs) on this device so photos open
// faster next time. Everything stored here is still encrypted; signing out deletes it.
const CACHE_NAME = 'photos-cache-v1';
const ORIGIN = 'https://cache.invalid';

export class BlobCache {
  #memory = new Map();
  #cache = null;
  #closed = false;

  constructor({ maxPacks = 48, name = CACHE_NAME } = {}) {
    this.maxPacks = maxPacks;
    this.name = name;
  }

  async #open() {
    if (this.#cache === null) {
      try {
        this.#cache = globalThis.caches ? await globalThis.caches.open(this.name) : false;
      } catch {
        this.#cache = false; // private browsing modes can refuse storage
      }
    }
    return this.#cache;
  }

  #url(kind, id) {
    return `${ORIGIN}/${kind}/${id}`;
  }

  async get(kind, id) {
    if (this.#closed) return null;
    const url = this.#url(kind, id);
    if (this.#memory.has(url)) return this.#memory.get(url);
    const cache = await this.#open();
    if (!cache) return null;
    try {
      const hit = await cache.match(url);
      return hit ? new Uint8Array(await hit.arrayBuffer()) : null;
    } catch {
      return null;
    }
  }

  async has(kind, id) {
    if (this.#closed) return false;
    const url = this.#url(kind, id);
    if (this.#memory.has(url)) return true;
    const cache = await this.#open();
    if (!cache) return false;
    try {
      return Boolean(await cache.match(url));
    } catch {
      return false;
    }
  }

  async put(kind, id, bytes) {
    if (this.#closed) return;
    const url = this.#url(kind, id);
    const cache = await this.#open();
    if (this.#closed) return;
    if (!cache) {
      this.#remember(url, bytes);
      return;
    }
    try {
      await cache.put(url, new Response(bytes, { headers: { 'content-type': 'application/octet-stream' } }));
      if (kind === 'pack') await this.#evictPacks(cache);
    } catch {
      this.#remember(url, bytes); // storage full: keep it for this visit only
    }
  }

  #remember(url, bytes) {
    this.#memory.set(url, bytes);
    const packs = [...this.#memory.keys()].filter((key) => key.includes('/pack/'));
    for (const key of packs.slice(0, Math.max(0, packs.length - 8))) this.#memory.delete(key);
  }

  async #evictPacks(cache) {
    // Cache keys come back in insertion order, so the oldest packs go first.
    const packs = (await cache.keys()).filter((request) => request.url.includes('/pack/'));
    for (const request of packs.slice(0, Math.max(0, packs.length - this.maxPacks))) await cache.delete(request);
  }

  /** Deletes everything stored and retires this cache: downloads still finishing store nothing. */
  async clear() {
    this.#closed = true;
    this.#memory.clear();
    this.#cache = null;
    try {
      if (globalThis.caches) await globalThis.caches.delete(this.name);
    } catch {
      // nothing stored
    }
  }
}
