// Entry point: signs in with a GitHub token, lists backups, unlocks one with its passphrase and
// shows its photos. The token is kept on this device only if the user asks; unlocked keys live
// in this tab's session storage and disappear when the tab closes.
import { config, tokenHelpUrl } from './config.js';
import { h } from './dom.js';
import { Gallery } from './gallery.js';
import { AuthError, GitHub, NotFoundError, RateLimitError } from './github.js';
import { Library, listBranches, unlockBranch } from './library.js';
import { Key, WrongPassphraseError } from './restic.js';
import { BlobCache } from './store.js';

const TOKEN_KEY = 'photos.token';
const KEY_PREFIX = 'photos.key.';

const root = document.getElementById('app');
let cache = new BlobCache();
const state = { gh: null, gallery: null, branch: null };
let routeSeq = 0;

function storedToken() {
  return localStorage.getItem(TOKEN_KEY) || sessionStorage.getItem(TOKEN_KEY);
}

function storedKey(branch) {
  try {
    const raw = sessionStorage.getItem(KEY_PREFIX + branch);
    return raw ? Key.fromJSON(JSON.parse(raw)) : null;
  } catch {
    return null;
  }
}

function branchHash(branch, itemId) {
  return `#/b/${encodeURIComponent(branch)}${itemId ? `/${encodeURIComponent(itemId)}` : ''}`;
}

function parseHash() {
  const parts = location.hash.replace(/^#\/?/, '').split('/');
  if (parts[0] !== 'b' || !parts[1]) return {};
  try {
    return { branch: decodeURIComponent(parts[1]), itemId: parts[2] ? decodeURIComponent(parts[2]) : null };
  } catch {
    return {};
  }
}

function go(hash) {
  if (location.hash === hash) route();
  else location.hash = hash;
}

function closeGallery() {
  state.gallery?.destroy();
  state.gallery = null;
  state.branch = null;
}

function screen(title, ...body) {
  closeGallery();
  root.replaceChildren(h('div', { class: 'screen' }, h('h1', {}, title), ...body));
  root.querySelector('input')?.focus();
}

function message(err) {
  if (err instanceof RateLimitError && err.resetAt) {
    return `${err.message} Try again after ${new Date(err.resetAt).toLocaleTimeString()}.`;
  }
  return err?.message || String(err);
}

function errorScreen(err, retry) {
  screen(
    'Something went wrong',
    h('p', { class: 'error', role: 'alert' }, message(err)),
    h('div', { class: 'row' }, h('button', { type: 'button', onClick: retry, text: 'Try again' }), h('a', { href: '#/' }, 'Back to backups')),
  );
}

function signOut() {
  localStorage.removeItem(TOKEN_KEY);
  sessionStorage.clear();
  closeGallery();
  state.gh = null;
  const old = cache;
  cache = new BlobCache();
  old.clear().finally(() => go('#/'));
}

function tokenScreen(problem) {
  const input = h('input', { type: 'password', name: 'token', autocomplete: 'off', spellcheck: false, required: true, 'aria-label': 'GitHub token' });
  const remember = h('input', { type: 'checkbox', checked: true });
  const status = h('p', { class: 'error', role: 'alert' }, problem ?? '');
  const button = h('button', { type: 'submit', text: 'Continue' });
  const form = h(
    'form',
    {
      onSubmit: async (event) => {
        event.preventDefault();
        const token = input.value.trim();
        if (!token) return;
        button.disabled = true;
        status.textContent = '';
        const gh = new GitHub(token);
        try {
          for (const repo of [config.thumbsRepo, config.backupRepo]) {
            try {
              await gh.repo(config.owner, repo);
            } catch (err) {
              if (err instanceof NotFoundError) {
                throw new Error(
                  `This token cannot read ${config.owner}/${repo}. Select both repositories when creating it, and ` +
                    'make sure an organization owner has approved it.',
                  { cause: err },
                );
              }
              throw err;
            }
          }
        } catch (err) {
          status.textContent = message(err);
          button.disabled = false;
          return;
        }
        (remember.checked ? localStorage : sessionStorage).setItem(TOKEN_KEY, token);
        state.gh = gh;
        route();
      },
    },
    h('label', {}, 'GitHub token', input),
    h('label', { class: 'check' }, remember, 'Remember on this device'),
    button,
    status,
  );
  screen(
    'Photos',
    h('p', {}, `Photo backups of the ${config.owner} family, decrypted in your browser. Sign in with a read-only GitHub token.`),
    h(
      'ol',
      { class: 'steps' },
      h('li', {}, `Accept the invitation to the `, h('strong', {}, config.owner), ' organization on GitHub.'),
      h(
        'li',
        {},
        h('a', { href: tokenHelpUrl, target: '_blank', rel: 'noopener noreferrer' }, 'Create a fine-grained token'),
        `: keep resource owner ${config.owner}, choose `,
        h('em', {}, 'Only select repositories'),
        ` and pick ${config.backupRepo} and ${config.thumbsRepo}. Contents is already set to read-only.`,
      ),
      h('li', {}, 'Paste the token here. It is only ever sent to GitHub.'),
    ),
    form,
  );
}

async function branchesScreen(seq) {
  screen('Loading backups\u2026', h('div', { class: 'spinner' }));
  let branches;
  try {
    branches = await listBranches(state.gh, config);
  } catch (err) {
    if (seq !== routeSeq) return;
    if (err instanceof AuthError) return forgetToken(err);
    if (err instanceof NotFoundError) {
      return screen('No thumbnails yet', h('p', {}, `${config.owner}/${config.thumbsRepo} is empty. The owner builds the thumbnails with scripts/build-thumbnails.sh.`));
    }
    return errorScreen(err, route);
  }
  if (seq !== routeSeq) return;
  screen(
    'Backups',
    branches.length
      ? h(
          'ul',
          { class: 'branches' },
          branches.map((branch) =>
            h(
              'li',
              {},
              h('a', { href: branchHash(branch.name) }, h('strong', {}, branch.name), storedKey(branch.name) ? h('span', { class: 'tag' }, 'unlocked') : null),
            ),
          ),
        )
      : h('p', {}, 'No backup has thumbnails yet.'),
    h('div', { class: 'row' }, h('button', { type: 'button', class: 'link', onClick: signOut, text: 'Sign out' })),
  );
}

function forgetToken(err) {
  localStorage.removeItem(TOKEN_KEY);
  sessionStorage.removeItem(TOKEN_KEY);
  state.gh = null;
  tokenScreen(message(err));
}

function unlockScreen(branch, seq) {
  const input = h('input', { type: 'password', name: 'passphrase', autocomplete: 'current-password', required: true, 'aria-label': 'Passphrase' });
  const status = h('p', { class: 'error', role: 'alert' });
  const bar = h('div', { class: 'bar' });
  const progress = h('div', { class: 'progress', hidden: true }, bar);
  const button = h('button', { type: 'submit', text: 'Unlock' });
  const form = h(
    'form',
    {
      onSubmit: async (event) => {
        event.preventDefault();
        button.disabled = true;
        input.disabled = true;
        status.textContent = '';
        progress.hidden = false;
        bar.style.setProperty('width', '0%');
        try {
          const { key, tree } = await unlockBranch(state.gh, config, branch, input.value, (p) =>
            bar.style.setProperty('width', `${Math.round(p * 100)}%`),
          );
          if (seq !== routeSeq) return; // the person moved on while the passphrase was checked
          sessionStorage.setItem(KEY_PREFIX + branch, JSON.stringify(key.toJSON()));
          await openGallery(branch, key, parseHash().itemId, { backupTree: tree }, seq);
        } catch (err) {
          if (seq !== routeSeq) return;
          if (err instanceof AuthError) return forgetToken(err);
          status.textContent = err instanceof WrongPassphraseError ? 'That passphrase does not unlock this backup.' : message(err);
          progress.hidden = true;
          button.disabled = false;
          input.disabled = false;
          input.select();
        }
      },
    },
    h('label', {}, 'Passphrase', input),
    button,
    progress,
    status,
  );
  screen(
    `Unlock ${branch}`,
    h('p', {}, 'Enter the passphrase of this backup. It stays in this browser tab and is forgotten when you close it.'),
    form,
    h('p', {}, h('a', { href: '#/' }, '\u2190 All backups')),
  );
}

async function openGallery(branch, key, itemId, trees, seq) {
  screen(`Opening ${branch}\u2026`, h('div', { class: 'spinner' }));
  let library;
  try {
    library = await Library.open({ gh: state.gh, cfg: config, cache, branch, key, ...trees });
  } catch (err) {
    if (seq !== routeSeq) return;
    if (err instanceof AuthError) return forgetToken(err);
    return errorScreen(err, route);
  }
  if (seq !== routeSeq) {
    library.dispose();
    return;
  }
  state.branch = branch;
  state.gallery = new Gallery(root, library, {
    itemHref: (id) => branchHash(branch, id),
    onBack: () => go('#/'),
    onLock: () => {
      sessionStorage.removeItem(KEY_PREFIX + branch);
      closeGallery();
      go(branchHash(branch));
    },
    onSignOut: signOut,
    onCloseItem: () => go(branchHash(branch)),
    onStepItem: (id) => {
      history.replaceState(null, '', branchHash(branch, id));
      state.gallery?.showItem(id);
    },
  });
  state.gallery.showItem(itemId);
}

async function route() {
  const seq = ++routeSeq;
  const token = storedToken();
  if (!token) return tokenScreen();
  state.gh ??= new GitHub(token);
  const { branch, itemId } = parseHash();
  if (!branch) return branchesScreen(seq);
  if (state.gallery && state.branch === branch) {
    state.gallery.showItem(itemId);
    return;
  }
  const key = storedKey(branch);
  if (!key) return unlockScreen(branch, seq);
  return openGallery(branch, key, itemId, {}, seq);
}

window.addEventListener('hashchange', route);
route();
