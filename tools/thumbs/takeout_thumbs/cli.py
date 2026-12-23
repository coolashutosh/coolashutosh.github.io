"""Command line: build a branch's thumbnails and push them to the thumbnails repository."""

from __future__ import annotations

import argparse
import getpass
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from takeout_thumbs import __version__, restic
from takeout_thumbs.build import build_catalog

DEFAULT_BACKUP_URL = "git@github.com:coolashutosh/takeout-backup.git"
DEFAULT_THUMBS_URL = "git@github.com:coolashutosh/takeout-thumbnails.git"
THUMBS_BRANCH = "main"
# The downloaded backup is only read. A push URL git cannot use makes any push from that copy fail.
READ_ONLY_PUSH_URL = "this-backup-copy-is-read-only"
_BRANCH = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")


class UsageError(Exception):
    """A problem the user can fix; printed without a traceback."""


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def git(*args: str | Path, capture: bool = False, check: bool = True, env: dict[str, str] | None = None) -> str:
    """Run git without a terminal on stdin, so ssh can never eat the user's typed input."""
    proc = subprocess.run(
        ["git", *(str(arg) for arg in args)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        check=False,
        env=env,
    )
    if check and proc.returncode != 0:
        detail = proc.stderr.decode(errors="replace").strip() if capture and proc.stderr else ""
        raise UsageError(f"git {' '.join(str(a) for a in args[:3])} failed{': ' + detail if detail else ''}")
    return proc.stdout.decode(errors="replace").strip() if capture and proc.stdout else ""


def git_bytes(repo: Path, *args: str) -> bytes:
    proc = subprocess.run(["git", "-C", str(repo), *args], stdin=subprocess.DEVNULL, capture_output=True, check=False)
    if proc.returncode != 0:
        raise UsageError(f"git {' '.join(args)} failed: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout


def branch_name(text: str) -> str:
    if not _BRANCH.match(text) or ".." in text or text.startswith(("-", ".")):
        raise UsageError(f"not a usable branch name: {text!r}")
    return text


def fetch_backup_branch(url: str, branch: str, dest: Path) -> str:
    """A blobless shallow copy of the branch; returns its commit. Files download at checkout."""
    ref = f"refs/remotes/origin/{branch}"
    if (dest / ".git").is_dir():
        git("-C", dest, "fetch", "--depth", "1", "--filter=blob:none", "origin", f"+refs/heads/{branch}:{ref}")
    else:
        if dest.exists():
            shutil.rmtree(dest)
        listed = git("ls-remote", "--heads", url, branch, capture=True)
        if not listed:
            raise UsageError(f"{url} has no branch {branch!r}")
        git(
            "clone",
            "--depth",
            "1",
            "--filter=blob:none",
            "--no-checkout",
            "--single-branch",
            "--branch",
            branch,
            url,
            dest,
        )
    git("-C", dest, "config", "remote.origin.pushurl", READ_ONLY_PUSH_URL)
    return git("-C", dest, "rev-parse", ref, capture=True)


def check_download_space(dest: Path, commit: str) -> None:
    """Refuse to start a download that cannot fit: git keeps each file twice (objects and checkout)."""
    listing = git("-C", dest, "ls-tree", "-r", "-l", commit, capture=True)
    missing = 0
    for line in listing.splitlines():
        meta, _, path = line.partition("\t")
        fields = meta.split()
        if len(fields) == 4 and fields[1] == "blob" and fields[3].isdigit() and not (dest / path).is_file():
            missing += int(fields[3])
    needed = 2 * missing + (1 << 30)
    free = shutil.disk_usage(dest).free
    if free < needed:
        raise UsageError(
            f"{dest} has {free / 1e9:.1f} GB free but the download needs about {needed / 1e9:.1f} GB; "
            "pass --workdir on a bigger disk, or --restic-repo with a local copy of the backup"
        )


def unlock_from_git(dest: Path, commit: str, passphrase: str) -> restic.Key:
    """Open the master key from the branch's key files before downloading anything else."""
    names = git("-C", dest, "ls-tree", "--name-only", f"{commit}:keys", capture=True).split()
    if not names:
        raise UsageError("the branch has no restic keys; is it a backup branch?")
    for name in names:
        try:
            return restic.open_key_file(git_bytes(dest, "cat-file", "blob", f"{commit}:keys/{name}"), passphrase)
        except restic.WrongPassphraseError:
            continue
    raise restic.WrongPassphraseError("wrong passphrase for this branch")


def read_passphrase(branch: str, password_file: str | None) -> str:
    if password_file:
        # Like restic's --password-file: a byte-order mark and surrounding whitespace are ignored.
        return Path(password_file).read_text(encoding="utf-8-sig").strip()
    if not sys.stdin.isatty() and not os.environ.get("TAKEOUT_THUMBS_ALLOW_PIPED_PASSPHRASE"):
        raise UsageError("run this in a terminal (it asks for the branch's passphrase) or pass --password-file")
    return getpass.getpass(f"Passphrase for backup branch {branch}: ")


def prepare_thumbs_repo(url: str, dest: Path) -> None:
    if (dest / ".git").is_dir():
        git("-C", dest, "fetch", "origin")
    else:
        if dest.exists():
            shutil.rmtree(dest)
        git("clone", url, dest)
    if git("-C", dest, "ls-remote", "--heads", "origin", THUMBS_BRANCH, capture=True):
        git("-C", dest, "checkout", "-q", "-f", "-B", THUMBS_BRANCH, f"origin/{THUMBS_BRANCH}")
        git("-C", dest, "clean", "-q", "-fdx")
    else:
        git("-C", dest, "symbolic-ref", "HEAD", f"refs/heads/{THUMBS_BRANCH}")


def commit_and_push(dest: Path, branch: str, push: bool) -> bool:
    git("-C", dest, "add", "-A", "--", branch)
    if subprocess.run(["git", "-C", str(dest), "diff", "--cached", "--quiet"], check=False).returncode == 0:
        _log("Thumbnails are already up to date")
        return False
    identity: list[str] = []
    if not git("-C", dest, "config", "user.email", capture=True, check=False):
        identity = ["-c", "user.name=takeout-thumbs", "-c", "user.email=takeout-thumbs@users.noreply.github.com"]
    # The builder pushes (or, with --no-push, does not) itself: keep commit hooks that push on their own,
    # such as an automatic checkpoint push, out of it.
    quiet_hooks = {**os.environ, "GIT_AUTOPUSH_DISABLE": "1"}
    git(*identity, "-C", dest, "commit", "-q", "-m", f"Update thumbnails for {branch}", env=quiet_hooks)
    if not push:
        return True
    for attempt in range(3):
        result = subprocess.run(
            ["git", "-C", str(dest), "push", "-q", "origin", f"HEAD:refs/heads/{THUMBS_BRANCH}"],
            stdin=subprocess.DEVNULL,
            check=False,
        )
        if result.returncode == 0:
            return True
        if attempt < 2:  # someone else pushed another branch's thumbnails meanwhile
            git(*identity, "-C", dest, "pull", "-q", "--rebase", "origin", THUMBS_BRANCH, env=quiet_hooks)
    raise UsageError("could not push the thumbnails; run the command again")


def build_command(args: argparse.Namespace) -> int:
    branch = branch_name(args.branch)
    workdir = Path(args.workdir).expanduser().resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    safe = branch.replace("/", "--")

    if args.restic_repo:
        repo = restic.Repository(Path(args.restic_repo).expanduser().resolve())
        passphrase = read_passphrase(branch, args.password_file)
        repo.unlock(passphrase)
    else:
        dest = workdir / f"backup-{safe}"
        _log(f"Fetching branch {branch} of {args.backup_url}")
        commit = fetch_backup_branch(args.backup_url, branch, dest)
        passphrase = read_passphrase(branch, args.password_file)
        key = unlock_from_git(dest, commit, passphrase)
        check_download_space(dest, commit)
        _log("Passphrase accepted; downloading the backup (this can take a while)")
        git("-C", dest, "checkout", "-q", "-f", "--detach", commit)
        repo = restic.Repository(dest)
        repo.use_key(key)
    del passphrase

    thumbs = workdir / "thumbnails"
    _log(f"Fetching {args.thumbs_url}")
    prepare_thumbs_repo(args.thumbs_url, thumbs)
    result = build_catalog(
        repo,
        branch,
        args.title,
        thumbs / branch,
        jobs=args.jobs,
        rebuild=args.rebuild,
    )
    pushed = commit_and_push(thumbs, branch, push=not args.no_push)
    _log(
        f"{result.items} items ({result.photos} photos, {result.videos} videos, "
        f"{result.motion} motion clips), {result.reused} thumbnails reused, {result.chunks} chunk files"
    )
    for path, error in result.failed[:20]:
        _log(f"  could not read {path}: {error}")
    if len(result.failed) > 20:
        _log(f"  ... and {len(result.failed) - 20} more")
    if pushed and not args.no_push:
        _log(f"Pushed to {args.thumbs_url} ({branch}/)")
    return 0


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="takeout-thumbs", description=__doc__)
    top.add_argument("--version", action="version", version=__version__)
    sub = top.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build", help="build and push the thumbnails of one backup branch")
    build.add_argument("branch", help="backup branch, for example checkashu1991")
    build.add_argument("--title", help="name shown in the viewer (default: the branch name)")
    build.add_argument(
        "--workdir",
        default=os.environ.get("TAKEOUT_THUMBS_WORKDIR", "~/.cache/takeout-thumbs"),
        help="where the backup is downloaded and the thumbnails are built (needs about twice the branch's size free)",
    )
    build.add_argument("--restic-repo", help="read this local restic repository instead of downloading the branch")
    build.add_argument("--backup-url", default=DEFAULT_BACKUP_URL, help="git URL of the backup repository")
    build.add_argument("--thumbs-url", default=DEFAULT_THUMBS_URL, help="git URL of the thumbnails repository")
    build.add_argument("--password-file", help="read the passphrase from this file instead of asking")
    build.add_argument("--jobs", type=int, default=min(8, os.cpu_count() or 1), help="parallel thumbnail workers")
    build.add_argument("--rebuild", action="store_true", help="regenerate every thumbnail")
    build.add_argument("--no-push", action="store_true", help="commit the thumbnails locally only")
    build.set_defaults(handler=build_command)
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        code: int = args.handler(args)
    except restic.WrongPassphraseError:
        _log("error: wrong passphrase for this branch")
        return 2
    except (UsageError, restic.ResticError) as exc:
        _log(f"error: {exc}")
        return 1
    except KeyboardInterrupt:
        _log("interrupted")
        return 130
    return code


if __name__ == "__main__":
    sys.exit(main())
