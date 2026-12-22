import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { test } from 'node:test';

import { config } from '../../src/config.js';
import { GitHub, NotFoundError } from '../../src/github.js';
import { Library, listBranches, unlockBranch } from '../../src/library.js';
import { WrongPassphraseError } from '../../src/restic.js';
import { BlobCache } from '../../src/store.js';
import { FakeGitHub } from '../support/fake-github.mjs';
import { loadFixture } from '../support/fixture.mjs';

const fx = loadFixture({ thumbnails: true });
const TOKEN = 'unit-test-token';
const staging = join(fx.repos.alice, '..', 'alice-work', 'staging', 'Takeout', 'Google Photos');

/** A GitHub client whose fetch is served by the fake API; blob bodies can be held back. */
function client(control = {}) {
  const fake = new FakeGitHub({
    owner: config.owner,
    token: TOKEN,
    repos: { [config.backupRepo]: fx.backup, [config.thumbsRepo]: fx.thumbs },
  });
  const fetchImpl = async (url, init) => {
    const headers = Object.fromEntries(Object.entries(init.headers).map(([k, v]) => [k.toLowerCase(), v]));
    const response = fake.handle({ method: 'GET', url, headers });
    if (control.hold && url.includes(`/${config.backupRepo}/git/blobs/`)) {
      // Like a real fetch, a held download fails as soon as its signal aborts.
      await Promise.race([
        control.hold(),
        new Promise((_, reject) => {
          const fail = () => reject(new DOMException('aborted', 'AbortError'));
          if (init.signal?.aborted) fail();
          init.signal?.addEventListener('abort', fail, { once: true });
        }),
      ]);
    }
    if (init.signal?.aborted) throw new DOMException('aborted', 'AbortError');
    return new Response(response.body, { status: response.status, headers: response.headers });
  };
  return { gh: new GitHub(TOKEN, { fetchImpl }), fake };
}

async function openAlice(control) {
  const { gh, fake } = client(control);
  const { key, tree } = await unlockBranch(gh, config, 'alice', fx.passphrases.alice);
  const library = await Library.open({ gh, cfg: config, cache: new BlobCache(), branch: 'alice', key, backupTree: tree });
  return { library, fake };
}

async function bytesOf(blob) {
  return Buffer.from(await blob.arrayBuffer());
}

test('branches with thumbnails are listed', async () => {
  const { gh } = client();
  assert.deepEqual((await listBranches(gh, config)).map((b) => b.name), ['alice', 'bob']);
});

test('a wrong passphrase is refused and an unknown branch is not found', async () => {
  const { gh } = client();
  await assert.rejects(unlockBranch(gh, config, 'alice', fx.passphrases.bob), WrongPassphraseError);
  await assert.rejects(unlockBranch(gh, config, 'carol', 'x'), NotFoundError);
});

test('originals are rebuilt byte for byte, with progress up to the full download', async () => {
  const { library } = await openAlice();
  const video = library.items.find((item) => item.kind === 'video');
  const seen = [];
  const blob = await library.assemble(video, { onProgress: (loaded, total) => seen.push([loaded, total]) });
  assert.ok((await bytesOf(blob)).equals(readFileSync(join(staging, video.path))));
  assert.equal(blob.type, 'video/mp4');
  const [lastLoaded, total] = seen.at(-1);
  assert.ok(total > video.size, 'whole packs are downloaded');
  assert.equal(lastLoaded, total);
  // A second look comes from the cache: nothing left to download.
  const again = [];
  await library.assemble(video, { onProgress: (loaded, t) => again.push([loaded, t]) });
  assert.deepEqual(again, [[0, 0]]);
});

test('cancelling one opening does not break another that needs the same pack', async () => {
  let release;
  const gate = new Promise((resolve) => {
    release = resolve;
  });
  const control = {};
  const { library } = await openAlice(control);
  control.hold = () => gate; // hold pack downloads only, after the keys and catalog are in
  const sharing = (() => {
    const byPack = new Map();
    for (const item of library.items) {
      for (const [pack] of item.blobs) {
        const other = byPack.get(pack);
        if (other && other !== item) return [other, item];
        byPack.set(pack, item);
      }
    }
    return null;
  })();
  assert.ok(sharing, 'the fixture has two items in one pack');
  const [first, second] = sharing;
  const controller = new AbortController();
  const cancelled = library.assemble(first, { signal: controller.signal });
  const wanted = library.assemble(second);
  await new Promise((resolve) => setTimeout(resolve, 20));
  controller.abort();
  await assert.rejects(cancelled, { name: 'AbortError' });
  release();
  const blob = await wanted;
  assert.ok((await bytesOf(blob)).equals(readFileSync(join(staging, second.path))));
});

test('every thumbnail decrypts to an image', async () => {
  const { library } = await openAlice();
  for (const item of library.items) {
    const url = await library.thumbnailUrl(item);
    assert.match(url, /^blob:/);
  }
  assert.equal(library.items.length, fx.expected.alice.length);
  assert.ok(library.items.every((item) => item.month !== 'unknown'));
  library.dispose();
});
