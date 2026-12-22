// Locates (or builds) the shared test fixture: Takeout-shaped media in restic repositories in git.
import { execFileSync } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

export const root = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..');

/** Builds the fixture into build/fixture unless TAKEOUT_FIXTURE names an existing one. */
export function fixtureDir() {
  const given = process.env.TAKEOUT_FIXTURE;
  if (given && existsSync(join(given, 'fixture.json'))) return given;
  const out = join(root, 'build', 'fixture');
  if (!existsSync(join(out, 'fixture.json'))) {
    const env = { ...process.env };
    delete env.PYTHONPATH;
    execFileSync(
      'uv',
      ['run', '--project', join(root, 'tools', 'thumbs'), 'python', join(root, 'tools', 'thumbs', 'tests', 'fixture.py'), out],
      { stdio: 'inherit', env },
    );
  }
  return out;
}

export function loadFixture() {
  const dir = fixtureDir();
  return { dir, ...JSON.parse(readFileSync(join(dir, 'fixture.json'), 'utf8')) };
}
