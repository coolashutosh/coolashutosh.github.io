import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';

import { config } from '../../src/config.js';
import { EmptyRepositoryError, GitHub, GitHubError, NotFoundError } from '../../src/github.js';
import { Library, listBranches, unlockBranch } from '../../src/library.js';
import { WrongPassphraseError } from '../../src/restic.js';
import { BlobCache } from '../../src/store.js';
import { FakeGitHub } from '../support/fake-github.mjs';
import { loadFixture } from '../support/fixture.mjs';

const fx = loadFixture({ thumbnails: true });
const TOKEN = 'unit-test-token';
const staging = join(fx.repos.alice, '..', 'alice-work', 'staging', 'Takeout', 'Google Photos');

/**
 * A GitHub client whose fetch is served by the fake API. Pack downloads can be held back
 * (control.hold), failed (control.fail(url) returning true) and their signals inspected.
 */
function client(control = {}, repos = { [config.backupRepo]: fx.backup, [config.thumbsRepo]: fx.thumbs }) {
  const fake = new FakeGitHub({ owner: config.owner, token: TOKEN, repos });
  control.signals = [];
  const fetchImpl = async (url, init) => {
    const headers = Object.fromEntries(Object.entries(init.headers).map(([k, v]) => [k.toLowerCase(), v]));
    const response = fake.handle({ method: 'GET', url, headers });
    const isPack = url.includes(`/${config.backupRepo}/git/blobs/`);
    if (isPack && control.fail?.(url)) return new Response('boom', { status: 500 });
    if (isPack && control.hold) {
      control.signals.push(init.signal);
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

async function openAlice(control, options = {}) {
  const { gh, fake } = client(control);
  const { key, tree } = await unlockBranch(gh, config, 'alice', fx.passphrases.alice);
  const library = await Library.open({ gh, cfg: config, cache: new BlobCache(), branch: 'alice', key, backupTree: tree, ...options });
  return { library, fake };
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function gate() {
  let release;
  const promise = new Promise((resolve) => {
    release = resolve;
  });
  return { promise, release };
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

test('an unwanted download is cancelled after a short grace', async () => {
  const held = gate();
  const control = {};
  const { library } = await openAlice(control, { cancelGraceMs: 50 });
  control.hold = () => held.promise;
  const video = library.items.find((item) => item.kind === 'video');
  const controller = new AbortController();
  const opening = library.assemble(video, { signal: controller.signal });
  await sleep(20);
  assert.ok(control.signals.length > 0);
  controller.abort();
  await assert.rejects(opening, { name: 'AbortError' });
  assert.ok(control.signals.every((signal) => !signal.aborted), 'kept during the grace');
  await sleep(150);
  assert.ok(control.signals.every((signal) => signal.aborted), 'cancelled once nobody wants it');
  held.release();
});

test('opening the same item again within the grace reuses the running download', async () => {
  const held = gate();
  const control = {};
  const { library, fake } = await openAlice(control, { cancelGraceMs: 500 });
  control.hold = () => held.promise;
  const video = library.items.find((item) => item.kind === 'video');
  const before = fake.blobRequests(config.backupRepo);
  const controller = new AbortController();
  const first = library.assemble(video, { signal: controller.signal });
  await sleep(20);
  controller.abort();
  await assert.rejects(first, { name: 'AbortError' });
  const second = library.assemble(video);
  await sleep(20);
  held.release();
  const blob = await second;
  assert.ok((await bytesOf(blob)).equals(readFileSync(join(staging, video.path))));
  const packs = new Set(video.blobs.map(([pack]) => pack)).size;
  assert.equal(fake.blobRequests(config.backupRepo) - before, packs, 'each pack was requested once');
});

test('a failed pack stops the other downloads and reports the failure', async () => {
  const held = gate();
  const control = {};
  const { library } = await openAlice(control, { cancelGraceMs: 30 });
  const video = library.items.find((item) => item.kind === 'video');
  const packIds = [...new Set(video.blobs.map(([pack]) => library.catalog.packs[pack]))];
  assert.ok(packIds.length >= 2);
  const failing = library.backupTree.get(`data/${packIds[0].slice(0, 2)}/${packIds[0]}`).sha;
  control.hold = () => held.promise;
  control.fail = (url) => url.endsWith(failing);
  await assert.rejects(library.assemble(video), (err) => err instanceof GitHubError && err.status === 500);
  await sleep(100);
  assert.ok(control.signals.length > 0);
  assert.ok(control.signals.every((signal) => signal.aborted), 'the other packs stop downloading');
  held.release();
});

test('closing a library stops its downloads', async () => {
  const held = gate();
  const control = {};
  const { library } = await openAlice(control, { cancelGraceMs: 10_000 });
  control.hold = () => held.promise;
  const video = library.items.find((item) => item.kind === 'video');
  const opening = library.assemble(video);
  await sleep(20);
  library.dispose();
  assert.ok(control.signals.every((signal) => signal.aborted));
  await assert.rejects(opening, { name: 'AbortError' });
  held.release();
});

test('every thumbnail decrypts, and the file that is not an image has none', async () => {
  const { library } = await openAlice();
  const missing = [];
  for (const item of library.items) {
    const url = await library.thumbnailUrl(item);
    if (url === null) missing.push(item.name);
    else assert.match(url, /^blob:/);
  }
  assert.deepEqual(missing, ['broken.jpg']);
  assert.equal(library.items.length, fx.expected.alice.length);
  // A scan from 1950 is the oldest item; months follow the device's time zone, like the viewer.
  const oldest = new Date(-631152000 * 1000);
  assert.equal(library.items.at(-1).name, 'scan_1950.jpg');
  assert.equal(library.items.at(-1).month, `${oldest.getFullYear()}-${String(oldest.getMonth() + 1).padStart(2, '0')}`);
  library.dispose();
});

test('an empty thumbnails repository reads as having no thumbnails', async () => {
  const empty = join(mkdtempSync(join(tmpdir(), 'empty-thumbs-')), 'thumbs.git');
  execFileSync('git', ['init', '-q', '--bare', empty]);
  const { gh } = client({}, { [config.backupRepo]: fx.backup, [config.thumbsRepo]: empty });
  await assert.rejects(listBranches(gh, config), (err) => err instanceof EmptyRepositoryError && err instanceof NotFoundError);
});
