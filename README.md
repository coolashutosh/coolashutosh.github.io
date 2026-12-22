# Photos

A private photo viewer for the Google Photos backups in
[`coolashutosh/takeout-backup`](https://github.com/coolashutosh/takeout-backup), served at
<https://coolashutosh.github.io>.

The backups are restic repositories, one per branch, and stay encrypted on GitHub. This site holds only
code: it downloads the encrypted files with your GitHub token and decrypts them in your browser
with the backup's passphrase. A fast thumbnail grid comes from
`coolashutosh/takeout-thumbnails`, which holds thumbnails encrypted with the same keys.

## Viewing the photos

1. Accept the invitation to the `coolashutosh` organization. Members can read its
   repositories but cannot change or delete anything.
2. [Create a fine-grained token](https://github.com/settings/personal-access-tokens/new?name=Photos%20viewer&description=Read-only%20access%20to%20the%20photo%20backups&target_name=coolashutosh&expires_in=365&contents=read):
   keep the resource owner `coolashutosh`, choose **Only select repositories**, pick
   `takeout-backup` and `takeout-thumbnails`, and leave **Contents** read-only. An
   organization owner approves it under *Settings, Personal access tokens, Pending requests*.
3. Open <https://coolashutosh.github.io>, paste the token, pick a backup and enter its
   passphrase.

What stays where:

- The token is kept in this browser only if you tick *Remember on this device*, and is only
  ever sent to `api.github.com`.
- The passphrase is never stored. The key it unlocks stays in the tab's session storage and
  is gone when the tab closes; *Lock* forgets it sooner.
- Downloaded files are cached in the browser still encrypted. *Sign out* deletes the token,
  the keys and the cache.
- Opening a photo downloads the 16 MB pack file that holds it; neighbouring photos are usually
  in the same pack, so they open instantly afterwards. A video plays once all of it has
  downloaded.
- Phones record most videos and motion clips in HEVC (H.265). Safari plays them, and so does
  Chrome on devices with HEVC hardware; elsewhere the viewer says so and offers the download.

## Organization settings (owner)

Every Pages site of the organization shares the `coolashutosh.github.io` origin, so a page
published from any other repository could read the tokens viewers keep in this browser. Under
the organization's *Settings, Member privileges*:

- *Base permissions*: **Read**, so members can see but not change anything.
- *Repository creation*: select neither Public nor Private, so only owners create repositories.
- *Pages creation*: deselect Public, so only owners publish sites.

Fine-grained tokens for the organization need an owner's approval by default; keep it that way.

## Building thumbnails (owner)

Run this after every backup, once per branch you backed up. It asks for the branch's passphrase,
downloads the branch, makes thumbnails and pushes them to `coolashutosh/takeout-thumbnails`.

```sh
set_git personal        # git must use the SSH key of an organization owner
scripts/build-thumbnails.sh BRANCH --workdir /path/with/free/space
```

- Needs `uv` and `git` on `PATH`. Videos are decoded in software by the FFmpeg that comes with
  PyAV, so no system FFmpeg or GPU is involved, and only the parts of a video needed for its
  thumbnail are decrypted.
- Downloading a branch needs free space in the work dir of about twice the branch's size (git
  keeps the download and the checkout). It checks before downloading.
- Right after a backup, `--restic-repo DIR` reads the restic repository the backup just wrote
  (the `repo` folder of its work dir) instead of downloading the branch again, and needs no
  extra space.
- `--title "Name"` sets the name the viewer shows. Re-running reuses existing thumbnails, so a
  later run only processes new files; `--rebuild` regenerates everything.
- `scripts/build-thumbnails.sh --help` lists every option.

## How it works

- Each thumbnails branch folder holds `catalog.bin` and `chunks/<sha256>.bin`. The catalog is
  JSON (compressed with zstd) listing every photo and video across all backup runs of the
  branch: name, album, date, size, description, people and place from the Takeout sidecars,
  the thumbnail's position in a chunk, and where each blob of the original sits in the
  backup's packs. Chunks hold thumbnails back to back, each encrypted on its own.
- Everything is sealed the way restic seals data (AES-256-CTR with Poly1305-AES) using the
  branch's restic master key, so the branch's passphrase opens it and nothing else does. The
  viewer reads the key files from the backup branch itself, so removing a key with
  `restic key remove` also stops that passphrase from opening the thumbnails.
- In the browser, `src/restic.js` derives the key with scrypt (`@noble/hashes`), checks MACs
  with Poly1305 (`@noble/ciphers`), decrypts with WebCrypto and decompresses with `fzstd`.
  These are bundled into `vendor/libs.js`; nothing loads from other sites, and the page's
  content security policy only allows connections to `api.github.com`.

## Development

```sh
make setup-dev   # Python env, npm packages, Playwright's Chromium
make run_tests   # builder tests, browser-crypto tests, browser tests
make lint        # ruff, mypy, eslint, and a check that vendor/libs.js matches the lock file
make serve       # http://127.0.0.1:4173
```

The tests build a fixture first: Takeout-shaped photos and videos (made with `ffmpeg`, which
only the tests need) backed up with the real `restic` into git branches, then the builder's
thumbnails. The browser tests serve GitHub's API
from those local repositories.
