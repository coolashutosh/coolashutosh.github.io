#!/bin/sh
# Build the thumbnails of one backup branch and push them to the thumbnails repository.
#
#   1. Make git use the SSH key of an owner of the coolashutosh organization
#      (for example `set_git personal`, GIT_SSH_COMMAND or ~/.ssh/config).
#   2. scripts/build-thumbnails.sh BRANCH --workdir /path/with/free/space
#
# It asks for the branch's passphrase. Needs uv, git, ffmpeg and ffprobe on PATH.
# Options: scripts/build-thumbnails.sh --help
set -eu
root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
if [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ]; then
  exec uv run --project "$root/tools/thumbs" python -m takeout_thumbs build --help
fi
exec uv run --project "$root/tools/thumbs" python -m takeout_thumbs build "$@"
