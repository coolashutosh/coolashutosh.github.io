// Where the photos live. The backup repository holds one restic repository per branch;
// the thumbnails repository holds each branch's encrypted catalog and thumbnails.
export const config = Object.freeze({
  owner: 'coolashutosh',
  backupRepo: 'takeout-backup',
  thumbsRepo: 'takeout-thumbnails',
  thumbsBranch: 'main',
  api: 'https://api.github.com',
});

// A fine-grained token creation page, pre-filled where GitHub allows it.
export const tokenHelpUrl =
  'https://github.com/settings/personal-access-tokens/new' +
  `?name=${encodeURIComponent('Photos viewer')}` +
  `&description=${encodeURIComponent('Read-only access to the photo backups')}` +
  `&target_name=${config.owner}&expires_in=365&contents=read`;
