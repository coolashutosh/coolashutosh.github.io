import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync, readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { test } from 'node:test';

import {
  decodeFile,
  decrypt,
  IntegrityError,
  Key,
  openBlob,
  openKeyFile,
  ResticError,
  sha256Hex,
  WrongPassphraseError,
} from '../../src/restic.js';
import { loadFixture } from '../support/fixture.mjs';

const fx = loadFixture();
const aliceRepo = fx.repos.alice;

function keyDocs(repo) {
  return readdirSync(join(repo, 'keys'))
    .sort()
    .map((name) => JSON.parse(readFileSync(join(repo, 'keys', name), 'utf8')));
}

function restic(repo, passphrase, ...args) {
  const env = { ...process.env, RESTIC_REPOSITORY: repo, RESTIC_PASSWORD: passphrase };
  return execFileSync('restic', ['--no-cache', ...args], { env, maxBuffer: 1 << 28 });
}

async function unlock(repo, passphrase) {
  for (const doc of keyDocs(repo)) {
    try {
      return await openKeyFile(doc, passphrase);
    } catch (err) {
      if (!(err instanceof WrongPassphraseError)) throw err;
    }
  }
  throw new WrongPassphraseError('no key opened');
}

const aliceKey = await unlock(aliceRepo, fx.passphrases.alice);

async function readRepoFile(repo, key, ...parts) {
  return decodeFile(await decrypt(key, new Uint8Array(readFileSync(join(repo, ...parts)))));
}

async function loadIndex(repo, key) {
  const blobs = new Map();
  for (const name of readdirSync(join(repo, 'index'))) {
    const doc = await readRepoFile(repo, key, 'index', name);
    for (const pack of doc.packs) for (const blob of pack.blobs) blobs.set(blob.id, { ...blob, pack: pack.id });
  }
  return blobs;
}

async function readBlob(repo, key, index, id) {
  const loc = index.get(id);
  const pack = readFileSync(join(repo, 'data', loc.pack.slice(0, 2), loc.pack));
  return openBlob(key, new Uint8Array(pack.subarray(loc.offset, loc.offset + loc.length)), loc.uncompressed_length, id);
}

async function* walk(repo, key, index, treeId, prefix = []) {
  const tree = JSON.parse(new TextDecoder().decode(await readBlob(repo, key, index, treeId)));
  for (const node of tree.nodes) {
    if (node.type === 'dir') yield* walk(repo, key, index, node.subtree, [...prefix, node.name]);
    else if (node.type === 'file') yield { parts: [...prefix, node.name], content: node.content ?? [] };
  }
}

test('every key file opens with its own passphrase to the same master key', async () => {
  const second = await unlock(aliceRepo, fx.passphrases['alice-second']);
  assert.deepEqual(second.toJSON(), aliceKey.toJSON());
  assert.equal(keyDocs(aliceRepo).length, 2);
});

test('a passphrase from another repository is refused', async () => {
  await assert.rejects(unlock(aliceRepo, fx.passphrases.bob), WrongPassphraseError);
});

test('a non-ASCII passphrase opens its repository', async () => {
  const key = await unlock(fx.repos.bob, fx.passphrases.bob);
  const config = JSON.parse(new TextDecoder().decode(await decrypt(key, new Uint8Array(readFileSync(join(fx.repos.bob, 'config'))))));
  assert.equal(config.version, 2);
});

test('the decrypted config matches restic cat config', async () => {
  const plain = await decrypt(aliceKey, new Uint8Array(readFileSync(join(aliceRepo, 'config'))));
  const ours = JSON.parse(new TextDecoder().decode(plain));
  const theirs = JSON.parse(restic(aliceRepo, fx.passphrases.alice, 'cat', 'config').toString());
  assert.deepEqual(ours, theirs);
});

test('every file of every snapshot reads back byte for byte', async () => {
  const index = await loadIndex(aliceRepo, aliceKey);
  const listed = restic(aliceRepo, fx.passphrases.alice, 'list', 'blobs').toString().trim().split('\n');
  assert.equal(index.size, listed.length);
  const snapshots = readdirSync(join(aliceRepo, 'snapshots'));
  assert.equal(snapshots.length, 2);
  let files = 0;
  let dumped = 0;
  for (const id of snapshots) {
    const snap = await readRepoFile(aliceRepo, aliceKey, 'snapshots', id);
    for await (const file of walk(aliceRepo, aliceKey, index, snap.tree)) {
      const parts = [];
      for (const blobId of file.content) parts.push(await readBlob(aliceRepo, aliceKey, index, blobId));
      const ours = Buffer.concat(parts);
      const path = `/${file.parts.join('/')}`;
      let theirs;
      if (existsSync(path)) {
        theirs = readFileSync(path);
      } else {
        // Removed from the export before the second backup: only restic still has it.
        theirs = restic(aliceRepo, fx.passphrases.alice, 'dump', id, path);
        dumped += 1;
      }
      assert.ok(ours.equals(theirs), path);
      files += 1;
    }
  }
  assert.ok(files >= 30, `read ${files} files`);
  assert.ok(dumped >= 2, 'the removed photo and its sidecar come from restic dump');
});

test('tampering anywhere fails the MAC check', async () => {
  const sealed = new Uint8Array(readFileSync(join(aliceRepo, 'config')));
  for (const position of [0, 20, sealed.length - 1]) {
    const broken = sealed.slice();
    broken[position] ^= 1;
    await assert.rejects(decrypt(aliceKey, broken), IntegrityError);
  }
  await assert.rejects(decrypt(aliceKey, sealed.subarray(0, 31)), IntegrityError);
});

test('a blob that does not match its id is refused', async () => {
  const index = await loadIndex(aliceRepo, aliceKey);
  const [id, loc] = [...index].find(([, blob]) => blob.type === 'data' && !blob.uncompressed_length) ??
    [...index].find(([, blob]) => blob.type === 'data');
  const pack = readFileSync(join(aliceRepo, 'data', loc.pack.slice(0, 2), loc.pack));
  const sealed = new Uint8Array(pack.subarray(loc.offset, loc.offset + loc.length));
  const wrongId = await sha256Hex(new TextEncoder().encode('something else'));
  await assert.rejects(openBlob(aliceKey, sealed, loc.uncompressed_length, wrongId), IntegrityError);
  assert.equal((await openBlob(aliceKey, sealed, loc.uncompressed_length, id)).length > 0, true);
});

test('repository files of unknown versions are refused', () => {
  assert.throws(() => decodeFile(new Uint8Array([7, 1, 2])), ResticError);
  assert.throws(() => decodeFile(new Uint8Array()), ResticError);
  assert.deepEqual(decodeFile(new TextEncoder().encode('{"a":1}')), { a: 1 });
});

test('master keys round trip through JSON and reject bad sizes', () => {
  assert.deepEqual(Key.fromJSON(aliceKey.toJSON()).toJSON(), aliceKey.toJSON());
  assert.throws(() => Key.fromJSON({ encrypt: 'AAAA', mac: { k: 'AAAA', r: 'AAAA' } }), ResticError);
  assert.throws(() => Key.fromJSON(null), ResticError);
});

test('key files with other derivations or absurd parameters are refused', async () => {
  const [doc] = keyDocs(aliceRepo);
  await assert.rejects(openKeyFile({ ...doc, kdf: 'argon2' }, 'x'), ResticError);
  await assert.rejects(openKeyFile({ ...doc, N: 2 ** 24, r: 64 }, 'x'), ResticError);
  await assert.rejects(openKeyFile({ ...doc, salt: 7 }, 'x'), ResticError);
});
