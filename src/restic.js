// Decrypts restic data in the browser: key files (scrypt), sealed repository files and blobs.
//
// restic seals data as IV (16 bytes) || AES-256-CTR ciphertext || Poly1305-AES tag (16 bytes),
// with the tag computed over the ciphertext. Repository files in format version 2 start with
// the byte 2 followed by a zstd frame; blobs are compressed when the index records an
// uncompressed length. A blob's id is the SHA-256 of its plaintext.
import { poly1305, scryptAsync, zstdDecompress } from '../vendor/libs.js';

const IV_SIZE = 16;
const MAC_SIZE = 16;
const COMPRESSED_FILE_VERSION = 2;
const MAX_SCRYPT_MEMORY = 1024 * 1024 * 1024;

export class ResticError extends Error {
  name = 'ResticError';
}

export class WrongPassphraseError extends ResticError {
  name = 'WrongPassphraseError';
}

export class IntegrityError extends ResticError {
  name = 'IntegrityError';
}

const subtle = globalThis.crypto.subtle;
const encoder = new TextEncoder();
const decoder = new TextDecoder();

export function base64ToBytes(text) {
  if (typeof text !== 'string') throw new ResticError('expected base64 text');
  const binary = atob(text);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) out[i] = binary.charCodeAt(i);
  return out;
}

export function bytesToBase64(bytes) {
  let binary = '';
  for (let i = 0; i < bytes.length; i += 1) binary += String.fromCharCode(bytes[i]);
  return btoa(binary);
}

export function toHex(bytes) {
  let out = '';
  for (const byte of bytes) out += byte.toString(16).padStart(2, '0');
  return out;
}

export async function sha256Hex(bytes) {
  return toHex(new Uint8Array(await subtle.digest('SHA-256', bytes)));
}

/** An AES-256 encryption key and its Poly1305-AES MAC key (k, r). */
export class Key {
  #cryptoKeys = null;

  constructor(encrypt, macK, macR) {
    if (encrypt?.length !== 32 || macK?.length !== 16 || macR?.length !== 16) {
      throw new ResticError('malformed key');
    }
    this.encrypt = Uint8Array.from(encrypt);
    this.macK = Uint8Array.from(macK);
    this.macR = Uint8Array.from(macR);
  }

  static fromJSON(doc) {
    try {
      return new Key(base64ToBytes(doc.encrypt), base64ToBytes(doc.mac.k), base64ToBytes(doc.mac.r));
    } catch (err) {
      if (err instanceof ResticError) throw err;
      throw new ResticError('malformed key');
    }
  }

  toJSON() {
    return {
      encrypt: bytesToBase64(this.encrypt),
      mac: { k: bytesToBase64(this.macK), r: bytesToBase64(this.macR) },
    };
  }

  cryptoKeys() {
    if (!this.#cryptoKeys) {
      this.#cryptoKeys = Promise.all([
        subtle.importKey('raw', this.encrypt, 'AES-CTR', false, ['encrypt', 'decrypt']),
        subtle.importKey('raw', this.macK, 'AES-CTR', false, ['encrypt']),
      ]);
    }
    return this.#cryptoKeys;
  }
}

function equalBytes(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i += 1) diff |= a[i] ^ b[i];
  return diff === 0;
}

async function poly1305Key(key, iv) {
  // AES_k(iv) is the first keystream block of AES-CTR started at iv.
  const [, macKey] = await key.cryptoKeys();
  const block = await subtle.encrypt({ name: 'AES-CTR', counter: iv, length: 128 }, macKey, new Uint8Array(16));
  const polyKey = new Uint8Array(32);
  polyKey.set(key.macR, 0);
  polyKey.set(new Uint8Array(block), 16);
  return polyKey;
}

/** Verifies and decrypts IV || ciphertext || tag. */
export async function decrypt(key, sealed) {
  if (!(sealed instanceof Uint8Array) || sealed.length < IV_SIZE + MAC_SIZE) {
    throw new IntegrityError('ciphertext too short');
  }
  const iv = sealed.slice(0, IV_SIZE);
  const ciphertext = sealed.subarray(IV_SIZE, sealed.length - MAC_SIZE);
  const tag = sealed.subarray(sealed.length - MAC_SIZE);
  if (!equalBytes(poly1305(ciphertext, await poly1305Key(key, iv)), tag)) {
    throw new IntegrityError('MAC check failed');
  }
  const [encryptKey] = await key.cryptoKeys();
  const plain = await subtle.decrypt({ name: 'AES-CTR', counter: iv, length: 128 }, encryptKey, ciphertext);
  return new Uint8Array(plain);
}

function zstd(data, size) {
  let out;
  try {
    out = size ? zstdDecompress(data, new Uint8Array(size)) : zstdDecompress(data);
  } catch (err) {
    throw new IntegrityError(`cannot decompress: ${err.message}`);
  }
  if (size && out.length !== size) throw new IntegrityError('decompressed size does not match');
  return out;
}

/** Parses a decrypted repository file: plain JSON, or version byte 2 followed by zstd JSON. */
export function decodeFile(plain) {
  if (!plain.length) throw new ResticError('empty repository file');
  const first = plain[0];
  if (first === 0x7b || first === 0x5b) return JSON.parse(decoder.decode(plain));
  if (first === COMPRESSED_FILE_VERSION) return JSON.parse(decoder.decode(zstd(plain.subarray(1))));
  throw new ResticError(`unknown repository file version ${first}`);
}

/** Decrypts a blob, decompresses it when it was stored compressed and checks it against its id. */
export async function openBlob(key, sealed, uncompressedLength, expectedId) {
  let plain = await decrypt(key, sealed);
  if (uncompressedLength) plain = zstd(plain, uncompressedLength);
  if (expectedId && (await sha256Hex(plain)) !== expectedId) {
    throw new IntegrityError(`blob ${expectedId.slice(0, 12)} does not match its id`);
  }
  return plain;
}

/** Derives the user key from a passphrase and decrypts the master key a key file protects. */
export async function openKeyFile(doc, passphrase, onProgress) {
  const { kdf, N, r, p, salt, data } = doc ?? {};
  if (kdf !== 'scrypt') throw new ResticError(`unsupported key derivation ${JSON.stringify(kdf)}`);
  if (![N, r, p].every(Number.isSafeInteger) || typeof salt !== 'string' || typeof data !== 'string') {
    throw new ResticError('malformed key file');
  }
  if (128 * r * (N + p + 2) > MAX_SCRYPT_MEMORY) throw new ResticError('key file asks for too much memory');
  const derived = await scryptAsync(encoder.encode(passphrase), base64ToBytes(salt), {
    N,
    r,
    p,
    dkLen: 64,
    maxmem: MAX_SCRYPT_MEMORY,
    onProgress,
  });
  const userKey = new Key(derived.subarray(0, 32), derived.subarray(32, 48), derived.subarray(48, 64));
  let master;
  try {
    master = await decrypt(userKey, base64ToBytes(data));
  } catch (err) {
    if (err instanceof IntegrityError) throw new WrongPassphraseError('wrong passphrase');
    throw err;
  }
  return Key.fromJSON(JSON.parse(decoder.decode(master)));
}
