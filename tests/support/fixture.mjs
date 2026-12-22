// Locates (or builds) the shared test fixture: Takeout-shaped media in restic repositories in git,
// with the thumbnails the builder makes for them.
import { execFileSync, spawnSync } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

export const root = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..');

function runFixtureScript(...args) {
  const env = { ...process.env };
  delete env.PYTHONPATH;
  execFileSync(
    'uv',
    ['run', '--project', join(root, 'tools', 'thumbs'), 'python', join(root, 'tools', 'thumbs', 'tests', 'fixture.py'), ...args],
    { stdio: 'inherit', env },
  );
}

function hasThumbnails(dir) {
  return spawnSync('git', ['--git-dir', join(dir, 'thumbs.git'), 'rev-parse', '--verify', '-q', 'main']).status === 0;
}

/** The fixture directory: TAKEOUT_FIXTURE when it names one, else build/fixture (built on demand). */
export function fixtureDir({ thumbnails = false } = {}) {
  const given = process.env.TAKEOUT_FIXTURE;
  const dir = given && existsSync(join(given, 'fixture.json')) ? given : join(root, 'build', 'fixture');
  if (!existsSync(join(dir, 'fixture.json'))) runFixtureScript(dir, '--with-thumbnails');
  else if (thumbnails && !hasThumbnails(dir)) runFixtureScript(dir, '--thumbnails-only');
  return dir;
}

export function loadFixture(options) {
  const dir = fixtureDir(options);
  return { dir, ...JSON.parse(readFileSync(join(dir, 'fixture.json'), 'utf8')) };
}
