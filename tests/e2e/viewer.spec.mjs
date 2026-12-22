import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdtempSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { expect, test } from '@playwright/test';

import { FakeGitHub } from '../support/fake-github.mjs';
import { loadFixture } from '../support/fixture.mjs';

const fx = loadFixture({ thumbnails: true });
const TOKEN = 'github_pat_fixture_token';
const staging = join(fx.repos.alice, '..', 'alice-work', 'staging', 'Takeout', 'Google Photos');
const aliceItems = fx.expected.alice;

function fake() {
  return new FakeGitHub({
    owner: 'coolashutosh',
    token: TOKEN,
    repos: { 'takeout-backup': fx.backup, 'takeout-thumbnails': fx.thumbs },
  });
}

async function signIn(page) {
  await page.goto('/');
  await page.getByLabel('GitHub token').fill(TOKEN);
  await page.getByRole('button', { name: 'Continue' }).click();
  await expect(page.getByRole('heading', { name: 'Backups' })).toBeVisible();
}

async function unlock(page, branch, passphrase) {
  await page.getByRole('link', { name: branch }).click();
  await expect(page.getByRole('heading', { name: `Unlock ${branch}` })).toBeVisible();
  await page.getByLabel('Passphrase').fill(passphrase);
  await page.getByRole('button', { name: 'Unlock' }).click();
}

function sha256(bytes) {
  return createHash('sha256').update(bytes).digest('hex');
}

test('a rejected token stays on the sign-in screen with the reason', async ({ page }) => {
  await fake().install(page);
  await page.goto('/');
  await page.getByLabel('GitHub token').fill('not-a-real-token');
  await page.getByRole('button', { name: 'Continue' }).click();
  await expect(page.getByRole('alert')).toContainText('GitHub rejected the token');
  await expect(page.getByRole('heading', { name: 'Photos' })).toBeVisible();
});

test('a token that cannot see a repository is explained', async ({ page }) => {
  const github = fake();
  delete github.repos['takeout-backup'];
  await github.install(page);
  await page.goto('/');
  await page.getByLabel('GitHub token').fill(TOKEN);
  await page.getByRole('button', { name: 'Continue' }).click();
  await expect(page.getByRole('alert')).toContainText('cannot read coolashutosh/takeout-backup');
});

test('unlocking shows every photo and video, newest first, with thumbnails', async ({ page }) => {
  await fake().install(page);
  await signIn(page);
  await expect(page.getByRole('link', { name: 'alice' })).toBeVisible();
  await expect(page.getByRole('link', { name: 'bob' })).toBeVisible();

  await unlock(page, 'alice', fx.passphrases.bob);
  await expect(page.getByRole('alert')).toHaveText('That passphrase does not unlock this backup.');
  await page.getByLabel('Passphrase').fill(fx.passphrases['alice-second']);
  await page.getByRole('button', { name: 'Unlock' }).click();

  await expect(page.getByRole('heading', { name: 'Alice' })).toBeVisible();
  const tiles = page.locator('.tile');
  await expect(tiles).toHaveCount(aliceItems.length);
  const titles = await tiles.evaluateAll((nodes) => nodes.map((n) => n.getAttribute('title').split(' \u2014 ')[0]));
  expect(titles).toEqual(aliceItems.map((item) => item.name));
  await expect(page.locator('.month h2').first()).toHaveText('January 2024');
  await expect(page.locator('.month h2').last()).toHaveText('January 1950');
  // Thumbnails load as they come near the screen.
  await tiles.last().scrollIntoViewIfNeeded();
  await expect(page.locator('.tile.loaded')).toHaveCount(aliceItems.length - 1);
  const broken = page.locator('.tile.no-thumb');
  await expect(broken).toHaveCount(1);
  await expect(broken).toHaveAttribute('title', /^broken\.jpg /);
  await expect(broken).toContainText('JPG');
  const sizes = await page.locator('.tile img').evaluateAll((imgs) => imgs.map((img) => [img.naturalWidth, img.naturalHeight]));
  for (const [width, height] of sizes) expect(Math.min(width, height)).toBeGreaterThan(100);
  await expect(page.locator('.tile', { hasText: '\u25b6 0:03' })).toHaveCount(1);
});

test('filters by kind, album and search text', async ({ page }) => {
  await fake().install(page);
  await signIn(page);
  await unlock(page, 'alice', fx.passphrases.alice);
  const tiles = page.locator('.tile');
  await expect(tiles).toHaveCount(aliceItems.length);
  await page.getByRole('button', { name: 'Videos' }).click();
  await expect(tiles).toHaveCount(1);
  await page.getByRole('button', { name: 'All' }).click();
  await page.getByLabel('Album').selectOption({ label: 'Summer Trip' });
  await expect(tiles).toHaveCount(1);
  await page.getByLabel('Album').selectOption({ label: 'All albums' });
  await page.getByLabel('Search').fill('alice beach');
  await expect(tiles).toHaveCount(1);
  await expect(tiles.first()).toHaveAttribute('title', /IMG_20230704_101500\.jpg/);
  await page.getByLabel('Search').fill('nothing like this');
  await expect(page.getByText('Nothing matches.')).toBeVisible();
});

test('the viewer opens originals byte for byte, steps between them and downloads', async ({ page }) => {
  const github = fake();
  await github.install(page);
  await signIn(page);
  await unlock(page, 'alice', fx.passphrases.alice);
  await page.locator('.tile[title^="IMG_1234.JPG "]').click();
  const full = page.locator('.lb-full');
  await expect(full).toBeVisible();
  expect(await full.evaluate((img) => [img.naturalWidth, img.naturalHeight])).toEqual([300, 300]);
  await expect(page).toHaveURL(/#\/b\/alice\/[0-9a-f]{16}$/);

  const download = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Download original' }).click();
  const file = await download;
  expect(file.suggestedFilename()).toBe('IMG_1234.JPG');
  expect(sha256(readFileSync(await file.path()))).toBe(sha256(readFileSync(join(staging, 'Photos from 2023', 'IMG_1234.JPG'))));

  // The next item is the older duplicate-named photo.
  await page.keyboard.press('ArrowRight');
  await expect(page.locator('.lb-title strong')).toHaveText('old_photo.jpg');
  await expect(full).toBeVisible();
  await page.getByRole('button', { name: 'Details' }).click();
  await expect(page.locator('.lb-info')).toContainText('Photos from 2022/old_photo.jpg');
  await page.keyboard.press('ArrowLeft');
  await expect(page.locator('.lb-title strong')).toHaveText('IMG_1234.JPG');
  await page.keyboard.press('Escape');
  await expect(page.locator('.lightbox')).toHaveCount(0);
  await expect(page).toHaveURL(/#\/b\/alice$/);
});

test('videos play and motion photos play their clip', async ({ page }) => {
  await fake().install(page);
  await signIn(page);
  await unlock(page, 'alice', fx.passphrases.alice);
  await page.getByRole('button', { name: 'Videos' }).click();
  await page.locator('.tile').first().click();
  const video = page.locator('video.lb-full');
  await expect(video).toBeVisible();
  await expect.poll(() => video.evaluate((v) => v.readyState)).toBeGreaterThanOrEqual(1);
  expect(await video.evaluate((v) => Math.round(v.duration))).toBe(3);
  await page.keyboard.press('Escape');

  await page.getByRole('button', { name: 'All' }).click();
  await page.locator('.tile[title^="PXL_20231225_080000123.MP.jpg"]').click();
  await expect(page.locator('img.lb-full')).toBeVisible();
  await page.getByRole('button', { name: 'Play motion' }).click();
  const clip = page.locator('video.motion');
  await expect(clip).toBeVisible();
  await expect.poll(() => clip.evaluate((v) => v.readyState)).toBeGreaterThanOrEqual(1);
});

test('videos the browser cannot decode offer a download instead of fetching them', async ({ page }) => {
  const github = fake();
  await github.install(page);
  await page.addInitScript(() => {
    const original = HTMLMediaElement.prototype.canPlayType;
    HTMLMediaElement.prototype.canPlayType = function (type) {
      return type.includes('avc1') ? '' : original.call(this, type);
    };
  });
  await signIn(page);
  await unlock(page, 'alice', fx.passphrases.alice);
  await page.getByRole('button', { name: 'Videos' }).click();
  const before = github.blobRequests('takeout-backup');
  await page.locator('.tile').first().click();
  await expect(page.locator('.lb-error')).toContainText('cannot play H.264 videos');
  expect(github.blobRequests('takeout-backup')).toBe(before);

  const download = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Download', exact: true }).click();
  const file = await download;
  expect(file.suggestedFilename()).toBe('VID_20231111_190000.mp4');
  expect(sha256(readFileSync(await file.path()))).toBe(sha256(readFileSync(join(staging, 'Photos from 2023', 'VID_20231111_190000.mp4'))));
  await page.getByRole('button', { name: 'Try anyway' }).click();
  await expect(page.locator('video.lb-full')).toBeVisible();
  await page.keyboard.press('Escape');

  await page.getByRole('button', { name: 'All' }).click();
  await page.locator('.tile[title^="PXL_20231225_080000123.MP.jpg"]').click();
  await expect(page.locator('img.lb-full')).toBeVisible();
  await page.getByRole('button', { name: 'Play motion' }).click();
  await expect(page.locator('.lb-error')).toContainText('cannot play H.264 motion clips');
  await page.getByRole('button', { name: 'Try anyway' }).click();
  await expect(page.locator('video.motion')).toBeVisible();
});

test('a deep link opens after unlocking, and reloads reuse the session and cache', async ({ page }) => {
  const github = fake();
  await github.install(page);
  await signIn(page);
  await unlock(page, 'alice', fx.passphrases.alice);
  await page.locator('.tile[title^="VID_20231111_190000.mp4"]').click();
  await expect(page.locator('video.lb-full')).toBeVisible();
  const link = page.url();
  const packDownloads = github.blobRequests('takeout-backup');

  await page.reload();
  await expect(page.locator('video.lb-full')).toBeVisible();
  // Keys and packs came from this tab's session and the on-device cache.
  expect(github.blobRequests('takeout-backup')).toBe(packDownloads);

  await page.getByRole('button', { name: 'Close' }).click();
  await page.getByRole('button', { name: 'Lock' }).click();
  await expect(page.getByRole('heading', { name: 'Unlock alice' })).toBeVisible();
  await page.goto(link);
  await expect(page.getByRole('heading', { name: 'Unlock alice' })).toBeVisible();
  await page.getByLabel('Passphrase').fill(fx.passphrases.alice);
  await page.getByRole('button', { name: 'Unlock' }).click();
  await expect(page.locator('video.lb-full')).toBeVisible();
});

test('each backup opens only with its own passphrase', async ({ page }) => {
  await fake().install(page);
  await signIn(page);
  await unlock(page, 'bob', fx.passphrases.alice);
  await expect(page.getByRole('alert')).toHaveText('That passphrase does not unlock this backup.');
  await page.getByLabel('Passphrase').fill(fx.passphrases.bob);
  await page.getByRole('button', { name: 'Unlock' }).click();
  await expect(page.getByRole('heading', { name: 'Bob' })).toBeVisible();
  await expect(page.locator('.tile')).toHaveCount(2);
});

test('signing out forgets the token, keys and cached data', async ({ page }) => {
  await fake().install(page);
  await signIn(page);
  await unlock(page, 'bob', fx.passphrases.bob);
  await expect(page.locator('.tile.loaded')).toHaveCount(2);
  expect(await page.evaluate(() => caches.keys())).toContain('photos-cache-v1');
  await page.getByRole('button', { name: 'Sign out' }).click();
  await expect(page.getByLabel('GitHub token')).toBeVisible();
  expect(await page.evaluate(() => [localStorage.length, sessionStorage.length])).toEqual([0, 0]);
  expect(await page.evaluate(() => caches.keys())).not.toContain('photos-cache-v1');
});

test('rate limits and expired tokens are reported', async ({ page }) => {
  const github = fake();
  await github.install(page);
  await signIn(page);
  github.rateLimited = true;
  await page.reload();
  await expect(page.getByRole('alert')).toContainText('rate limit');
  github.rateLimited = false;
  github.token = 'rotated';
  await page.getByRole('button', { name: 'Try again' }).click();
  await expect(page.getByRole('alert')).toContainText('GitHub rejected the token');
  await expect(page.getByLabel('GitHub token')).toBeVisible();
});

test('an empty thumbnails repository says there are no thumbnails yet', async ({ page }) => {
  const empty = join(mkdtempSync(join(tmpdir(), 'empty-thumbs-')), 'thumbs.git');
  execFileSync('git', ['init', '-q', '--bare', empty]);
  const github = fake();
  github.repos['takeout-thumbnails'] = empty;
  await github.install(page);
  await page.goto('/');
  await page.getByLabel('GitHub token').fill(TOKEN);
  await page.getByRole('button', { name: 'Continue' }).click();
  await expect(page.getByRole('heading', { name: 'No thumbnails yet' })).toBeVisible();
});

test('backing out while a passphrase is checked does not open that backup', async ({ page }) => {
  const github = fake();
  // Slow down the backup's key files so the person can leave before the check finishes.
  github.delay = (url) => (url.includes('/takeout-backup/git/blobs/') ? 1500 : 0);
  await github.install(page);
  await signIn(page);
  await page.getByRole('link', { name: 'alice' }).click();
  await page.getByLabel('Passphrase').fill(fx.passphrases.alice);
  await page.getByRole('button', { name: 'Unlock' }).click();
  await page.getByRole('link', { name: '\u2190 All backups' }).click();
  await page.getByRole('link', { name: 'bob' }).click();
  await expect(page.getByRole('heading', { name: 'Unlock bob' })).toBeVisible();
  await page.waitForTimeout(4000);
  await expect(page.getByRole('heading', { name: 'Unlock bob' })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Alice' })).toHaveCount(0);
  expect(await page.evaluate(() => Object.keys(sessionStorage).filter((k) => k.startsWith('photos.key.')))).toEqual([]);
});

test('signing out while thumbnails download leaves nothing cached', async ({ page }) => {
  const chunks = execFileSync('git', ['--git-dir', fx.thumbs, 'ls-tree', '-r', 'main', 'bob/chunks'])
    .toString()
    .trim()
    .split('\n')
    .map((line) => line.split(/\s+/)[2]);
  const github = fake();
  github.delay = (url) => (chunks.some((sha) => url.endsWith(sha)) ? 1500 : 0);
  await github.install(page);
  await signIn(page);
  await unlock(page, 'bob', fx.passphrases.bob);
  await expect(page.locator('.tile')).toHaveCount(2);
  await page.getByRole('button', { name: 'Sign out' }).click();
  await expect(page.getByLabel('GitHub token')).toBeVisible();
  await page.waitForTimeout(3000);
  expect(await page.evaluate(() => caches.keys())).not.toContain('photos-cache-v1');
});
