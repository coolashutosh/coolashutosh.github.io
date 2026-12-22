// A small client for the parts of the GitHub REST API the viewer uses: repository checks,
// recursive tree listings and raw blob downloads. All calls send the user's token.
import { config } from './config.js';

export class GitHubError extends Error {
  name = 'GitHubError';

  constructor(message, status = 0) {
    super(message);
    this.status = status;
  }
}

export class AuthError extends GitHubError {
  name = 'AuthError';
}

export class NotFoundError extends GitHubError {
  name = 'NotFoundError';
}

/** GitHub answers 409 to git database calls on a repository with no commits yet. */
export class EmptyRepositoryError extends NotFoundError {
  name = 'EmptyRepositoryError';
}

export class RateLimitError extends GitHubError {
  name = 'RateLimitError';

  constructor(message, status, resetAt) {
    super(message, status);
    this.resetAt = resetAt;
  }
}

function pathSegments(ref) {
  return ref.split('/').map(encodeURIComponent).join('/');
}

export class GitHub {
  constructor(token, { api = config.api, fetchImpl = globalThis.fetch.bind(globalThis) } = {}) {
    this.token = token;
    this.api = api;
    this.fetchImpl = fetchImpl;
  }

  async request(path, { accept = 'application/vnd.github+json', signal } = {}) {
    let response;
    try {
      response = await this.fetchImpl(`${this.api}${path}`, {
        headers: {
          Accept: accept,
          Authorization: `Bearer ${this.token}`,
          'X-GitHub-Api-Version': '2022-11-28',
        },
        signal,
      });
    } catch (err) {
      if (err?.name === 'AbortError') throw err;
      throw new GitHubError('Could not reach GitHub. Check your connection and try again.');
    }
    if (response.ok) return response;
    const remaining = response.headers.get('x-ratelimit-remaining');
    if (response.status === 401) throw new AuthError('GitHub rejected the token. It may have expired or been revoked.', 401);
    if ((response.status === 403 || response.status === 429) && remaining === '0') {
      const reset = Number(response.headers.get('x-ratelimit-reset')) * 1000;
      throw new RateLimitError('GitHub rate limit reached for this token.', response.status, reset || null);
    }
    if (response.status === 404) throw new NotFoundError('Not found, or this token cannot see it.', 404);
    if (response.status === 409) throw new EmptyRepositoryError('The repository is empty.', 409);
    if (response.status === 403) {
      throw new GitHubError('GitHub refused access. The token may still be waiting for approval.', 403);
    }
    throw new GitHubError(`GitHub answered ${response.status}.`, response.status);
  }

  async json(path, options) {
    return (await this.request(path, options)).json();
  }

  repo(owner, name) {
    return this.json(`/repos/${owner}/${name}`);
  }

  async branchCommit(owner, name, branch) {
    const ref = await this.json(`/repos/${owner}/${name}/git/ref/heads/${pathSegments(branch)}`);
    return ref.object.sha;
  }

  /** Every file on a branch: path -> { sha, size }. */
  async tree(owner, name, branch) {
    const commit = await this.branchCommit(owner, name, branch);
    const doc = await this.json(`/repos/${owner}/${name}/git/trees/${commit}?recursive=1`);
    if (doc.truncated) throw new GitHubError('The repository listing is too large to read.');
    const files = new Map();
    for (const entry of doc.tree) {
      if (entry.type === 'blob') files.set(entry.path, { sha: entry.sha, size: entry.size });
    }
    return files;
  }

  /** A file's bytes by its git blob id, reporting progress as (loaded, total). */
  async blob(owner, name, sha, { size = 0, onProgress, signal } = {}) {
    const response = await this.request(`/repos/${owner}/${name}/git/blobs/${sha}`, {
      accept: 'application/vnd.github.raw+json',
      signal,
    });
    if (!response.body || !onProgress) return new Uint8Array(await response.arrayBuffer());
    const total = size || Number(response.headers.get('content-length')) || 0;
    const reader = response.body.getReader();
    const chunks = [];
    let loaded = 0;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      chunks.push(value);
      loaded += value.length;
      onProgress(loaded, total);
    }
    const out = new Uint8Array(loaded);
    let offset = 0;
    for (const chunk of chunks) {
      out.set(chunk, offset);
      offset += chunk.length;
    }
    return out;
  }
}
