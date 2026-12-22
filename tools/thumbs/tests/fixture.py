"""Build a test fixture: Takeout-shaped media backed up into restic repositories in git.

The layout matches what myth produces: each backup branch is a restic repository
(format version 2) committed at the root of an orphan branch of one git repository.

    python tests/fixture.py OUT_DIR

writes ``OUT_DIR/backup.git`` (bare, branches ``alice`` and ``bob``),
``OUT_DIR/thumbs.git`` (bare, empty), ``OUT_DIR/passphrases.json`` and
``OUT_DIR/expected.json``. Needs ``restic``, ``ffmpeg`` and ``git`` on PATH.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

PASSPHRASES = {
    "alice": "correct horse battery staple",
    "alice-second": "a second key for alice",
    "bob": "bob's passphrase \u00fcn\u00efcode",
}

GP = ("Takeout", "Google Photos")


def _run(args: list[str], env: dict[str, str] | None = None, cwd: Path | None = None) -> str:
    proc = subprocess.run(args, env=env, cwd=cwd, capture_output=True, text=True, stdin=subprocess.DEVNULL, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"{args[0]} failed ({proc.returncode}): {proc.stderr.strip()[-2000:]}")
    return proc.stdout


def _image(path: Path, size: tuple[int, int], color: tuple[int, int, int], **save: Any) -> None:
    img = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(img)
    w, h = size
    # An asymmetric mark (top-left square) so orientation handling is visible in tests.
    draw.rectangle((0, 0, w // 4, h // 4), fill=(255, 255, 255))
    draw.line((0, h - 1, w - 1, 0), fill=(0, 0, 0), width=max(1, w // 50))
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, **save)


def _exif(taken: str | None, orientation: int | None = None) -> Image.Exif:
    exif = Image.Exif()
    if orientation:
        exif[0x0112] = orientation
    if taken:
        exif.get_ifd(0x8769)[0x9003] = taken
    return exif


def _sidecar(path: Path, title: str, taken: int, **extra: Any) -> None:
    doc: dict[str, Any] = {
        "title": title,
        "description": extra.pop("description", ""),
        "photoTakenTime": {"timestamp": str(taken), "formatted": ""},
        "creationTime": {"timestamp": str(taken + 3600), "formatted": ""},
        "geoData": extra.pop("geo", {"latitude": 0.0, "longitude": 0.0, "altitude": 0.0}),
    }
    doc.update(extra)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2))


def _video(path: Path, seconds: float, size: str, bitrate: str, created: str | None, *, noise: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    args = [
        "ffmpeg",
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={size}:rate=25",
        "-t",
        str(seconds),
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-b:v",
        bitrate,
        "-f",
        "mp4",
    ]
    if noise:
        # Per-frame noise keeps the encoder near the requested bitrate, so the file spans several packs.
        args += ["-vf", "noise=alls=60:allf=t"]
    if created:
        args += ["-metadata", f"creation_time={created}"]
    _run([*args, str(path)])


def _portrait_clip(path: Path, seconds: float) -> None:
    """A clip stored landscape with a display rotation of -90 degrees, as phones record portrait video.

    The frames show the white top-left mark of :func:`_image`; shown upright it sits top-right.
    """
    work = path.parent / f".{path.name}.work"
    work.mkdir(parents=True)
    _image(work / "still.png", (320, 240), (40, 160, 40))
    _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-loop",
            "1",
            "-i",
            str(work / "still.png"),
            "-t",
            str(seconds),
            "-r",
            "25",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-f",
            "mp4",
            str(work / "landscape.mp4"),
        ]
    )
    _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-display_rotation",
            "-90",
            "-i",
            str(work / "landscape.mp4"),
            "-c",
            "copy",
            "-f",
            "mp4",
            str(path),
        ]
    )
    shutil.rmtree(work)


def make_media(root: Path) -> list[dict[str, Any]]:
    """Write Takeout-shaped media under ``root`` and describe the items a viewer should show."""
    gp = root.joinpath(*GP)
    y2023, y2022, album = gp / "Photos from 2023", gp / "Photos from 2022", gp / "Summer Trip"
    expected: list[dict[str, Any]] = []

    # A rotated photo (EXIF orientation 6) that also sits in an album.
    for folder in (y2023, album):
        _image(folder / "IMG_20230704_101500.jpg", (400, 300), (200, 40, 40), exif=_exif("2023:07:04 10:15:00", 6))
        _sidecar(
            folder / "IMG_20230704_101500.jpg.supplemental-metadata.json",
            "IMG_20230704_101500.jpg",
            1688465700,
            description="Beach day",
            geo={"latitude": 36.6, "longitude": -121.9, "altitude": 3.0},
            people=[{"name": "Alice"}],
        )
    (album / "metadata.json").write_text(json.dumps({"title": "Summer Trip", "description": ""}))
    expected.append(
        {
            "name": "IMG_20230704_101500.jpg",
            "kind": "photo",
            "taken": 1688465700,
            "w": 300,
            "h": 400,
            "albums": ["Summer Trip"],
            "desc": "Beach day",
        }
    )

    # A motion photo: the still and its clip are one item.
    _image(y2023 / "PXL_20231225_080000123.MP.jpg", (320, 240), (40, 160, 40))
    _sidecar(
        y2023 / "PXL_20231225_080000123.MP.jpg.supplemental-metadata.json", "PXL_20231225_080000123.MP.jpg", 1703491200
    )
    _portrait_clip(y2023 / "PXL_20231225_080000123.MP", 1.5)
    expected.append(
        {"name": "PXL_20231225_080000123.MP.jpg", "kind": "photo", "taken": 1703491200, "motion": True, "albums": []}
    )

    # A larger video, spread over several packs.
    _video(y2023 / "VID_20231111_190000.mp4", 3, "640x360", "24M", "2023-11-11T19:00:00Z", noise=True)
    _sidecar(y2023 / "VID_20231111_190000.mp4.supplemental-metadata.json", "VID_20231111_190000.mp4", 1699729200)
    expected.append({"name": "VID_20231111_190000.mp4", "kind": "video", "taken": 1699729200, "albums": []})

    # Duplicate names: Takeout puts the counter after the extension on the sidecar.
    _image(y2023 / "IMG_1234.JPG", (300, 300), (40, 40, 200))
    _sidecar(y2023 / "IMG_1234.JPG.supplemental-metadata.json", "IMG_1234.JPG", 1680000000)
    _image(y2023 / "IMG_1234(1).JPG", (300, 300), (40, 200, 200))
    _sidecar(y2023 / "IMG_1234.JPG.supplemental-metadata(1).json", "IMG_1234.JPG", 1680000500)
    expected.append({"name": "IMG_1234.JPG", "kind": "photo", "taken": 1680000000, "albums": []})
    expected.append({"name": "IMG_1234(1).JPG", "kind": "photo", "taken": 1680000500, "albums": []})

    # A long name whose sidecar name Takeout truncated.
    long_name = "a_very_long_file_name_that_takeout_truncates_in_the_sidecar_name_01.jpg"
    _image(y2023 / long_name, (360, 240), (120, 120, 0))
    _sidecar(y2023 / ((long_name + ".supplemental-metadata")[:46] + ".json"), long_name, 1690000000)
    expected.append({"name": long_name, "kind": "photo", "taken": 1690000000, "albums": []})

    # An older export: plain ".json" sidecar.
    _image(y2022 / "old_photo.jpg", (300, 200), (90, 30, 120))
    _sidecar(y2022 / "old_photo.jpg.json", "old_photo.jpg", 1650000000)
    expected.append({"name": "old_photo.jpg", "kind": "photo", "taken": 1650000000, "albums": []})

    # No sidecar: the date comes from EXIF (no offset, read as UTC).
    _image(y2022 / "no_sidecar.jpg", (240, 320), (10, 90, 60), exif=_exif("2022:03:01 12:00:00"))
    expected.append({"name": "no_sidecar.jpg", "kind": "photo", "taken": 1646136000, "albums": []})

    # A PNG with transparency.
    img = Image.new("RGBA", (200, 120), (255, 0, 0, 0))
    ImageDraw.Draw(img).ellipse((10, 10, 110, 110), fill=(0, 128, 255, 255))
    img.save(y2022 / "screenshot.png")
    _sidecar(y2022 / "screenshot.png.supplemental-metadata.json", "screenshot.png", 1640000000)
    expected.append({"name": "screenshot.png", "kind": "photo", "taken": 1640000000, "albums": []})

    # A file that is not really an image: listed without a thumbnail, and reported.
    (y2022 / "broken.jpg").write_bytes(b"\xff\xd8\xff\xe0 this is not an image " * 20)
    _sidecar(y2022 / "broken.jpg.supplemental-metadata.json", "broken.jpg", 1630000000)
    expected.append({"name": "broken.jpg", "kind": "photo", "taken": 1630000000, "albums": [], "broken": True})

    # A 45-character name: the sidecar name is cut to "<name>." before ".json".
    name45 = ("PXL_20200913_" + "f" * 40)[:41] + ".jpg"
    _image(y2022 / name45, (300, 200), (200, 120, 60))
    _sidecar(y2022 / ((name45 + ".supplemental-metadata")[:46] + ".json"), name45, 1600000000)
    expected.append({"name": name45, "kind": "photo", "taken": 1600000000, "albums": []})

    # A scan dated before 1970: Google stores a negative time.
    _image(y2022 / "scan_1950.jpg", (300, 240), (110, 100, 90))
    _sidecar(y2022 / "scan_1950.jpg.supplemental-metadata.json", "scan_1950.jpg", -631152000)
    expected.append({"name": "scan_1950.jpg", "kind": "photo", "taken": -631152000, "albums": []})

    # Files that are not media.
    (root / "Takeout" / "archive_browser.html").write_text("<html></html>")
    (gp / "print-subscriptions.json").write_text("{}")
    return expected


def _restic_env(repo: Path, passphrase: str, cache: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("RESTIC_")}
    env.update(RESTIC_REPOSITORY=str(repo), RESTIC_PASSWORD=passphrase, RESTIC_CACHE_DIR=str(cache))
    return env


def _restic_backup(repo: Path, passphrase: str, source: Path, cache: Path) -> None:
    env = _restic_env(repo, passphrase, cache)
    _run(["restic", "backup", str(source), "--pack-size", "4", "--compression", "auto", "--quiet"], env)


def _commit_branch(restic_repo: Path, bare: Path, branch: str) -> None:
    work = restic_repo
    (work / ".gitignore").write_text("locks/\n")
    (work / ".gitattributes").write_text("* binary\n")
    git = ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", "-c", "commit.gpgsign=false"]
    _run([*git, "init", "-q", "-b", branch, str(work)])
    _run([*git, "-C", str(work), "add", "-A"])
    _run([*git, "-C", str(work), "commit", "-q", "-m", f"backup {branch}"])
    _run([*git, "-C", str(work), "push", "-q", str(bare), f"{branch}:{branch}"])


def build_fixture(out: Path) -> dict[str, Any]:
    """Create the fixture under ``out`` (which must not exist) and return its description."""
    for tool in ("restic", "ffmpeg", "git"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"{tool} is not on PATH")
    out.mkdir(parents=True)
    cache = out / "restic-cache"
    bare = out / "backup.git"
    _run(["git", "init", "-q", "--bare", "-b", "main", str(bare)])
    # Blobless clones (what the builder makes) need filters enabled on a file:// remote.
    _run(["git", "-C", str(bare), "config", "uploadpack.allowFilter", "true"])
    _run(["git", "init", "-q", "--bare", "-b", "main", str(out / "thumbs.git")])

    # alice: two backup runs; the second export lacks one photo and adds another.
    staging = out / "alice-work" / "staging"
    expected = make_media(staging)
    alice_repo = out / "alice-restic"
    env = _restic_env(alice_repo, PASSPHRASES["alice"], cache)
    _run(["restic", "init", "--repository-version", "2", "--quiet"], env)
    _restic_backup(alice_repo, PASSPHRASES["alice"], staging, cache)
    (staging.joinpath(*GP, "Photos from 2022", "old_photo.jpg")).unlink()
    (staging.joinpath(*GP, "Photos from 2022", "old_photo.jpg.json")).unlink()
    y2024 = staging.joinpath(*GP, "Photos from 2024")
    _image(y2024 / "IMG_20240101_000001.jpg", (300, 240), (220, 180, 20))
    _sidecar(y2024 / "IMG_20240101_000001.jpg.supplemental-metadata.json", "IMG_20240101_000001.jpg", 1704067201)
    expected.append({"name": "IMG_20240101_000001.jpg", "kind": "photo", "taken": 1704067201, "albums": []})
    _restic_backup(alice_repo, PASSPHRASES["alice"], staging, cache)
    second = out / "second-passphrase"
    second.write_text(PASSPHRASES["alice-second"])
    _run(["restic", "key", "add", "--new-password-file", str(second), "--quiet"], env)
    second.unlink()
    _commit_branch(alice_repo, bare, "alice")

    # bob: one small backup with its own passphrase.
    bob_staging = out / "bob-work" / "staging"
    bob_gp = bob_staging.joinpath(*GP, "Photos from 2021")
    _image(bob_gp / "bob_1.jpg", (300, 200), (10, 10, 10))
    _sidecar(bob_gp / "bob_1.jpg.supplemental-metadata.json", "bob_1.jpg", 1610000000)
    _image(bob_gp / "bob_2.jpg", (200, 300), (250, 250, 250))
    _sidecar(bob_gp / "bob_2.jpg.supplemental-metadata.json", "bob_2.jpg", 1620000000)
    bob_repo = out / "bob-restic"
    env = _restic_env(bob_repo, PASSPHRASES["bob"], cache)
    _run(["restic", "init", "--repository-version", "2", "--quiet"], env)
    _restic_backup(bob_repo, PASSPHRASES["bob"], bob_staging, cache)
    _commit_branch(bob_repo, bare, "bob")
    shutil.rmtree(cache, ignore_errors=True)

    description = {
        "backup": str(bare),
        "thumbs": str(out / "thumbs.git"),
        "repos": {"alice": str(alice_repo), "bob": str(bob_repo)},
        "passphrases": PASSPHRASES,
        "expected": {
            "alice": sorted(expected, key=lambda item: -int(item["taken"])),
            "bob": [
                {"name": "bob_2.jpg", "kind": "photo", "taken": 1620000000, "albums": []},
                {"name": "bob_1.jpg", "kind": "photo", "taken": 1610000000, "albums": []},
            ],
        },
    }
    (out / "fixture.json").write_text(json.dumps(description, indent=2))
    return description


def build_thumbnails(out: Path) -> None:
    """Run the builder for every fixture branch, pushing into ``out/thumbs.git``."""
    from takeout_thumbs.cli import main  # noqa: PLC0415 - only needed for this step

    for branch, passphrase_name in (("alice", "alice"), ("bob", "bob")):
        secret = out / f"{branch}.passphrase"
        secret.write_text(PASSPHRASES[passphrase_name])
        code = main(
            [
                "build",
                branch,
                "--title",
                branch.capitalize(),
                "--workdir",
                str(out / "builder-work"),
                "--backup-url",
                (out / "backup.git").as_uri(),
                "--thumbs-url",
                (out / "thumbs.git").as_uri(),
                "--password-file",
                str(secret),
                "--jobs",
                "2",
            ]
        )
        secret.unlink()
        if code != 0:
            raise RuntimeError(f"building thumbnails for {branch} failed ({code})")
    shutil.rmtree(out / "builder-work", ignore_errors=True)


if __name__ == "__main__":
    args = sys.argv[1:]
    flags = {"--with-thumbnails", "--thumbnails-only"}
    paths = [arg for arg in args if arg not in flags]
    if len(paths) != 1:
        sys.exit("usage: fixture.py OUT_DIR [--with-thumbnails | --thumbnails-only]")
    target = Path(paths[0]).resolve()
    if "--thumbnails-only" not in args:
        build_fixture(target)
    if "--with-thumbnails" in args or "--thumbnails-only" in args:
        build_thumbnails(target)
