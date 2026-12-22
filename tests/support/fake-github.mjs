// Serves the GitHub REST endpoints the viewer uses from local bare git repositories, for
// Playwright's page.route(). Every response carries the CORS headers api.github.com sends.
import { execFileSync } from 'node:child_process';

const CORS = {
  'access-control-allow-origin': '*',
  'access-control-allow-headers': 'Authorization, Content-Type, X-GitHub-Api-Version, Accept',
  'access-control-allow-methods': 'GET, OPTIONS',
  'access-control-expose-headers': 'ETag, X-RateLimit-Remaining, X-RateLimit-Reset',
};

function git(gitDir, ...args) {
  return execFileSync('git', ['--git-dir', gitDir, ...args], { maxBuffer: 1 << 30 });
}

export class FakeGitHub {
  constructor({ owner, token, repos }) {
    this.owner = owner;
    this.token = token;
    this.repos = repos; // name -> bare repository path
    this.requests = [];
    this.rateLimited = false;
  }

  blobRequests(repo) {
    return this.requests.filter((r) => r.path.startsWith(`/repos/${this.owner}/${repo}/git/blobs/`)).length;
  }

  json(status, body) {
    return { status, headers: { ...CORS, 'content-type': 'application/json' }, body: JSON.stringify(body) };
  }

  handle({ method, url, headers }) {
    const { pathname } = new URL(url);
    if (method === 'OPTIONS') return { status: 204, headers: CORS, body: '' };
    this.requests.push({ path: pathname, accept: headers.accept });
    if (headers.authorization !== `Bearer ${this.token}`) return this.json(401, { message: 'Bad credentials' });
    if (this.rateLimited) {
      return {
        status: 403,
        headers: { ...CORS, 'x-ratelimit-remaining': '0', 'x-ratelimit-reset': String(Math.floor(Date.now() / 1000) + 600) },
        body: JSON.stringify({ message: 'API rate limit exceeded' }),
      };
    }
    const match = /^\/repos\/([^/]+)\/([^/]+)(\/.*)?$/.exec(pathname);
    const gitDir = match && match[1] === this.owner ? this.repos[match[2]] : null;
    if (!gitDir) return this.json(404, { message: 'Not Found' });
    const rest = match[3] ?? '';
    if (!rest) return this.json(200, { name: match[2], private: true });
    let m;
    if ((m = /^\/git\/ref\/heads\/(.+)$/.exec(rest))) {
      // Like GitHub: git database calls on a repository without commits answer 409.
      if (!git(gitDir, 'for-each-ref').toString().trim()) return this.json(409, { message: 'Git Repository is empty.' });
      const branch = m[1].split('/').map(decodeURIComponent).join('/');
      try {
        const sha = git(gitDir, 'rev-parse', '--verify', `refs/heads/${branch}`).toString().trim();
        return this.json(200, { ref: `refs/heads/${branch}`, object: { sha, type: 'commit' } });
      } catch {
        return this.json(404, { message: 'Not Found' });
      }
    }
    if ((m = /^\/git\/trees\/([0-9a-f]{40})$/.exec(rest))) {
      const lines = git(gitDir, 'ls-tree', '-r', '-l', m[1]).toString().trim().split('\n').filter(Boolean);
      const tree = lines.map((line) => {
        const [meta, path] = line.split('\t');
        const [mode, type, sha, size] = meta.split(/\s+/);
        return { path, mode, type, sha, size: Number(size) };
      });
      return this.json(200, { sha: m[1], tree, truncated: false });
    }
    if ((m = /^\/git\/blobs\/([0-9a-f]{40})$/.exec(rest))) {
      let bytes;
      try {
        bytes = git(gitDir, 'cat-file', 'blob', m[1]);
      } catch {
        return this.json(404, { message: 'Not Found' });
      }
      if (headers.accept === 'application/vnd.github.raw+json') {
        return { status: 200, headers: { ...CORS, 'content-type': 'application/octet-stream' }, body: bytes };
      }
      return this.json(200, { sha: m[1], size: bytes.length, encoding: 'base64', content: bytes.toString('base64') });
    }
    return this.json(404, { message: 'Not Found' });
  }

  /** Installs the fake on a Playwright page (or browser context). `delay(url)` can slow answers down. */
  async install(target) {
    await target.route('https://api.github.com/**', async (route) => {
      const request = route.request();
      const response = this.handle({ method: request.method(), url: request.url(), headers: request.headers() });
      const wait = this.delay?.(request.url()) ?? 0;
      if (wait) await new Promise((resolve) => setTimeout(resolve, wait));
      await route.fulfill(response).catch(() => {}); // the page may be gone by then
    });
  }
}
