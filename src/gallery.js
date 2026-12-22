// The photo grid (grouped by month, with filters) and the full-screen viewer.
import { formatBytes, formatDate, formatDuration, formatMonth, h } from './dom.js';

const KIND_LABELS = { all: 'All', photo: 'Photos', video: 'Videos' };

// Codec strings for canPlayType, for the codecs phones and cameras record (names as ffprobe gives them).
const CODEC_TYPES = {
  h264: 'video/mp4; codecs="avc1.640028"',
  hevc: 'video/mp4; codecs="hvc1.1.6.L120.90"',
  vp9: 'video/webm; codecs="vp09.00.10.08"',
  av1: 'video/mp4; codecs="av01.0.08M.08"',
  mpeg4: 'video/mp4; codecs="mp4v.20.8"',
};
const CODEC_NAMES = { h264: 'H.264', hevc: 'HEVC (H.265)', vp9: 'VP9', av1: 'AV1', mpeg4: 'MPEG-4' };

/** False only when the browser says it cannot decode the video's codec. */
function canPlay(record) {
  const type = CODEC_TYPES[record.codec];
  return !type || document.createElement('video').canPlayType(type) !== '';
}

function matches(item, { kind, album, query }) {
  if (kind !== 'all' && item.kind !== kind) return false;
  if (album !== '' && !(item.albums ?? []).includes(Number(album))) return false;
  if (!query) return true;
  const haystack = [item.name, item.desc, ...(item.people ?? []), ...item.albumNames].join('\n').toLowerCase();
  return query
    .toLowerCase()
    .split(/\s+/)
    .filter(Boolean)
    .every((word) => haystack.includes(word));
}

export class Gallery {
  constructor(root, library, handlers) {
    this.root = root;
    this.library = library;
    this.handlers = handlers;
    this.filters = { kind: 'all', album: '', query: '' };
    this.visible = library.items;
    this.observer = new IntersectionObserver((entries) => this.#onVisible(entries), { rootMargin: '800px 0px' });
    this.lightbox = new Lightbox(this);
    this.#render();
  }

  #render() {
    const lib = this.library;
    const photos = lib.items.filter((item) => item.kind === 'photo').length;
    const kindButtons = Object.entries(KIND_LABELS).map(([kind, label]) =>
      h('button', {
        type: 'button',
        class: 'chip',
        'aria-pressed': String(this.filters.kind === kind),
        dataset: { kind },
        onClick: () => this.#setFilter({ kind }),
        text: label,
      }),
    );
    this.kindButtons = kindButtons;
    const albumSelect = h(
      'select',
      { 'aria-label': 'Album', onChange: (event) => this.#setFilter({ album: event.target.value }) },
      h('option', { value: '' }, 'All albums'),
      lib.albums.map((name, index) => h('option', { value: String(index) }, name)),
    );
    let searchTimer;
    const search = h('input', {
      type: 'search',
      placeholder: 'Search names, people, places',
      'aria-label': 'Search',
      onInput: (event) => {
        clearTimeout(searchTimer);
        searchTimer = setTimeout(() => this.#setFilter({ query: event.target.value.trim() }), 200);
      },
    });
    this.countLabel = h('span', { class: 'count' });
    this.grid = h('div', { class: 'grid-sections' });
    this.root.replaceChildren(
      h(
        'header',
        { class: 'topbar' },
        h('button', { type: 'button', class: 'link', onClick: this.handlers.onBack, text: '\u2190 Backups' }),
        h('h1', { class: 'title' }, lib.title),
        h('span', { class: 'summary' }, `${photos} photos, ${lib.items.length - photos} videos`),
        h(
          'div',
          { class: 'actions' },
          h('button', { type: 'button', class: 'link', onClick: this.handlers.onLock, text: 'Lock' }),
          h('button', { type: 'button', class: 'link', onClick: this.handlers.onSignOut, text: 'Sign out' }),
        ),
      ),
      h(
        'div',
        { class: 'filters' },
        h('div', { class: 'chips', role: 'group', 'aria-label': 'Show' }, kindButtons),
        lib.albums.length ? albumSelect : null,
        search,
        this.countLabel,
      ),
      this.grid,
    );
    this.#renderGrid();
  }

  #setFilter(change) {
    Object.assign(this.filters, change);
    for (const button of this.kindButtons) {
      button.setAttribute('aria-pressed', String(button.dataset.kind === this.filters.kind));
    }
    this.#renderGrid();
  }

  #renderGrid() {
    this.observer.disconnect();
    this.visible = this.library.items.filter((item) => matches(item, this.filters));
    this.countLabel.textContent = this.visible.length === this.library.items.length ? '' : `${this.visible.length} shown`;
    const sections = [];
    let current = null;
    for (const [position, item] of this.visible.entries()) {
      if (!current || current.month !== item.month) {
        current = { month: item.month, tiles: [] };
        sections.push(current);
      }
      current.tiles.push(this.#tile(item, position));
    }
    this.grid.replaceChildren(
      ...sections.map((section) =>
        h(
          'section',
          { class: 'month' },
          h('h2', {}, formatMonth(section.month)),
          h('div', { class: 'grid' }, section.tiles),
        ),
      ),
    );
    if (!this.visible.length) this.grid.append(h('p', { class: 'empty' }, 'Nothing matches.'));
  }

  #tile(item, position) {
    const badge =
      item.kind === 'video'
        ? h('span', { class: 'badge' }, `\u25b6 ${formatDuration(item.dur)}`)
        : item.motion
          ? h('span', { class: 'badge', title: 'Motion photo' }, '\u25ce')
          : null;
    const img = h('img', { alt: item.name, decoding: 'async', draggable: 'false' });
    const tile = h(
      'a',
      {
        class: `tile${item.thumb ? '' : ' no-thumb'}`,
        href: this.handlers.itemHref(item.id),
        dataset: { id: item.id, position: String(position) },
        title: `${item.name} \u2014 ${formatDate(item.taken)}`,
      },
      item.thumb ? img : h('span', { class: 'ext' }, item.name.split('.').pop()?.toUpperCase() ?? '?'),
      badge,
    );
    if (item.thumb) this.observer.observe(tile);
    return tile;
  }

  #onVisible(entries) {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      const tile = entry.target;
      this.observer.unobserve(tile);
      const item = this.library.byId.get(tile.dataset.id);
      this.library.thumbnailUrl(item).then(
        (url) => {
          const img = tile.querySelector('img');
          if (url && img) {
            img.addEventListener('load', () => tile.classList.add('loaded'), { once: true });
            img.src = url;
          }
        },
        () => tile.classList.add('broken'),
      );
    }
  }

  /** Opens the viewer on an item id, or closes it when id is null. */
  showItem(id) {
    const item = id ? this.library.byId.get(id) : null;
    if (item) this.lightbox.open(item);
    else this.lightbox.close();
  }

  neighbour(item, step) {
    let index = this.visible.indexOf(item);
    if (index === -1) index = this.library.items.indexOf(item);
    const list = this.visible.includes(item) ? this.visible : this.library.items;
    return list[index + step] ?? null;
  }

  destroy() {
    this.observer.disconnect();
    this.lightbox.close();
    this.library.dispose();
  }
}

class Lightbox {
  constructor(gallery) {
    this.gallery = gallery;
    this.el = null;
    this.item = null;
    this.urls = [];
    this.controller = null;
    this.onKey = (event) => this.#key(event);
  }

  #build() {
    this.titleEl = h('div', { class: 'lb-title' });
    this.stage = h('div', { class: 'lb-stage' });
    this.progress = h('div', { class: 'lb-progress', hidden: true }, h('div', { class: 'bar' }), h('span', { class: 'text' }));
    this.info = h('div', { class: 'lb-info', hidden: true });
    this.downloadButton = h('button', { type: 'button', class: 'icon', title: 'Download original', 'aria-label': 'Download original', onClick: () => this.#download() }, '\u2913');
    this.motionButton = h('button', { type: 'button', class: 'icon', title: 'Play motion', 'aria-label': 'Play motion', onClick: () => this.#playMotion() }, '\u25ce');
    this.closeButton = h('button', { type: 'button', class: 'icon', title: 'Close', 'aria-label': 'Close', onClick: () => this.gallery.handlers.onCloseItem() }, '\u2715');
    this.prevButton = h('button', { type: 'button', class: 'nav prev', 'aria-label': 'Previous', onClick: () => this.#step(-1) }, '\u2039');
    this.nextButton = h('button', { type: 'button', class: 'nav next', 'aria-label': 'Next', onClick: () => this.#step(1) }, '\u203a');
    this.el = h(
      'div',
      { class: 'lightbox', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Photo viewer' },
      h(
        'div',
        { class: 'lb-top' },
        this.titleEl,
        h(
          'div',
          { class: 'lb-actions' },
          this.motionButton,
          h('button', { type: 'button', class: 'icon', title: 'Details', 'aria-label': 'Details', onClick: () => { this.info.hidden = !this.info.hidden; } }, 'i'),
          this.downloadButton,
          this.closeButton,
        ),
      ),
      this.stage,
      this.prevButton,
      this.nextButton,
      this.progress,
      this.info,
    );
    let startX = null;
    this.stage.addEventListener('pointerdown', (event) => {
      startX = event.clientX;
    });
    this.stage.addEventListener('pointerup', (event) => {
      if (startX !== null && Math.abs(event.clientX - startX) > 60) this.#step(event.clientX < startX ? 1 : -1);
      startX = null;
    });
  }

  open(item) {
    if (!this.el) this.#build();
    if (!this.el.isConnected) {
      document.body.append(this.el);
      document.addEventListener('keydown', this.onKey);
      document.body.classList.add('viewing');
      this.returnFocus = document.activeElement;
    }
    if (this.item?.id === item.id) return;
    this.item = item;
    this.#show(item);
    this.closeButton.focus({ preventScroll: true });
  }

  close() {
    if (!this.el?.isConnected) return;
    this.controller?.abort();
    this.#revoke();
    this.el.remove();
    document.removeEventListener('keydown', this.onKey);
    document.body.classList.remove('viewing');
    const tile = this.item && this.gallery.grid.querySelector(`[data-id="${this.item.id}"]`);
    this.item = null;
    (tile ?? this.returnFocus)?.focus?.({ preventScroll: false });
  }

  #revoke() {
    for (const url of this.urls) URL.revokeObjectURL(url);
    this.urls = [];
  }

  #step(direction) {
    const next = this.item && this.gallery.neighbour(this.item, direction);
    if (next) this.gallery.handlers.onStepItem(next.id);
  }

  #key(event) {
    if (event.key === 'Escape') this.gallery.handlers.onCloseItem();
    else if (event.key === 'ArrowRight') this.#step(1);
    else if (event.key === 'ArrowLeft') this.#step(-1);
  }

  async #show(item) {
    this.controller?.abort();
    this.#revoke();
    const controller = new AbortController();
    this.controller = controller;
    const lib = this.gallery.library;
    this.titleEl.replaceChildren(h('strong', {}, item.name), h('span', {}, formatDate(item.taken)));
    this.#renderInfo(item);
    this.motionButton.hidden = !item.motion;
    this.prevButton.hidden = !this.gallery.neighbour(item, -1);
    this.nextButton.hidden = !this.gallery.neighbour(item, 1);
    this.original = null;
    this.progress.hidden = true;
    const preview = h('img', { class: 'lb-preview', alt: '' });
    this.stage.replaceChildren(preview);
    lib.thumbnailUrl(item).then((url) => {
      if (url && this.item === item) preview.src = url;
    }, () => {});
    if (item.kind === 'video' && !canPlay(item)) {
      this.stage.append(
        this.#unplayable(item, 'video', () => this.#load(item, controller)),
      );
      return;
    }
    await this.#load(item, controller);
  }

  async #load(item, controller) {
    const lib = this.gallery.library;
    this.stage.querySelector('.lb-error')?.remove();
    this.#setProgress(0, 0);
    try {
      const blob = await lib.assemble(item, {
        signal: controller.signal,
        onProgress: (loaded, total) => this.#setProgress(loaded, total),
      });
      if (this.item !== item || controller.signal.aborted) return;
      this.original = blob;
      const url = URL.createObjectURL(blob);
      this.urls.push(url);
      this.progress.hidden = true;
      const poster = this.stage.querySelector('.lb-preview')?.src;
      this.stage.replaceChildren(item.kind === 'video' ? this.#video(url, item, poster) : this.#image(url, item));
    } catch (err) {
      if (err?.name === 'AbortError' || this.item !== item) return;
      this.progress.hidden = true;
      this.stage.append(h('p', { class: 'lb-error' }, `Could not open this file: ${err.message}`));
    }
  }

  /** A note that the browser cannot decode this video, with a way to try anyway or download it. */
  #unplayable(record, what, tryAnyway) {
    const codec = CODEC_NAMES[record.codec] ?? record.codec;
    const note = h(
      'div',
      { class: 'lb-error' },
      h('p', {}, `This browser cannot play ${codec} ${what}s. Download it to watch it, or try anyway.`),
      h(
        'div',
        { class: 'row' },
        h('button', { type: 'button', onClick: () => { note.remove(); tryAnyway(); }, text: 'Try anyway' }),
        h('button', { type: 'button', onClick: () => this.#download(record), text: 'Download' }),
      ),
    );
    return note;
  }

  #image(url, item) {
    const img = h('img', { class: 'lb-full', alt: item.name, src: url });
    img.addEventListener('error', () => {
      const ext = item.name.split('.').pop()?.toUpperCase();
      img.replaceWith(h('p', { class: 'lb-error' }, `This browser cannot show ${ext} files. Use the download button to save it.`));
    });
    return img;
  }

  #video(url, item, poster) {
    const video = h('video', { class: 'lb-full', src: url, poster, controls: true, autoplay: true, playsInline: true });
    video.addEventListener('error', () => {
      video.replaceWith(h('p', { class: 'lb-error' }, `This browser cannot play ${item.name}. Use the download button to save it.`));
    });
    return video;
  }

  async #playMotion({ force = false } = {}) {
    const item = this.item;
    if (!item?.motion) return;
    const existing = this.stage.querySelector('video.motion');
    if (existing) {
      existing.remove();
      return;
    }
    this.stage.querySelector('.lb-error')?.remove();
    if (!force && !canPlay(item.motion)) {
      this.stage.append(this.#unplayable(item.motion, 'motion clip', () => this.#playMotion({ force: true })));
      return;
    }
    try {
      const blob = await this.gallery.library.assemble(item.motion, {
        signal: this.controller?.signal,
        onProgress: (l, t) => this.#setProgress(l, t),
      });
      if (this.item !== item) return;
      this.progress.hidden = true;
      const url = URL.createObjectURL(blob);
      this.urls.push(url);
      const clip = h('video', { class: 'lb-full motion', src: url, autoplay: true, loop: true, muted: true, playsInline: true });
      clip.addEventListener('error', () => {
        clip.replaceWith(h('p', { class: 'lb-error' }, 'This browser cannot play the motion clip.'));
      });
      this.stage.append(clip);
    } catch (err) {
      if (this.item !== item) return;
      this.progress.hidden = true;
      this.stage.append(h('p', { class: 'lb-error' }, `Could not play the motion clip: ${err.message}`));
    }
  }

  #setProgress(loaded, total) {
    const bar = this.progress.querySelector('.bar');
    const text = this.progress.querySelector('.text');
    this.progress.hidden = false;
    if (!total) {
      bar.style.setProperty('width', '100%');
      text.textContent = 'Decrypting\u2026';
      return;
    }
    bar.style.setProperty('width', `${Math.min(100, (100 * loaded) / total).toFixed(1)}%`);
    text.textContent = `Downloading ${formatBytes(loaded)} of ${formatBytes(total)}`;
  }

  #renderInfo(item) {
    const rows = [
      ['Taken', formatDate(item.taken, { dateStyle: 'full', timeStyle: 'short' })],
      ['File', `${item.path} (${formatBytes(item.size)})`],
      item.w && item.h ? ['Size', `${item.w} \u00d7 ${item.h}`] : null,
      item.dur ? ['Length', formatDuration(item.dur)] : null,
      item.albumNames.length ? ['Albums', item.albumNames.join(', ')] : null,
      item.people?.length ? ['People', item.people.join(', ')] : null,
      item.desc ? ['Description', item.desc] : null,
    ].filter(Boolean);
    const place = item.geo
      ? h(
          'a',
          {
            href: `https://www.openstreetmap.org/?mlat=${item.geo[0]}&mlon=${item.geo[1]}#map=15/${item.geo[0]}/${item.geo[1]}`,
            target: '_blank',
            rel: 'noopener noreferrer',
          },
          `${item.geo[0].toFixed(4)}, ${item.geo[1].toFixed(4)}`,
        )
      : null;
    this.info.replaceChildren(
      h(
        'dl',
        {},
        rows.map(([label, value]) => [h('dt', {}, label), h('dd', {}, value)]),
        place ? [h('dt', {}, 'Place'), h('dd', {}, place)] : null,
      ),
    );
  }

  async #download(record = this.item) {
    const item = this.item;
    if (!record || !item) return;
    let blob = record === item ? this.original : null;
    try {
      blob ??= await this.gallery.library.assemble(record, {
        signal: this.controller?.signal,
        onProgress: (l, t) => this.#setProgress(l, t),
      });
    } catch (err) {
      if (this.item !== item || err?.name === 'AbortError') return;
      this.progress.hidden = true;
      this.stage.append(h('p', { class: 'lb-error' }, `Could not download this file: ${err.message}`));
      return;
    }
    if (this.item === item) this.progress.hidden = true;
    const url = URL.createObjectURL(blob);
    const link = h('a', { href: url, download: record.name, hidden: true });
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60_000);
  }
}
