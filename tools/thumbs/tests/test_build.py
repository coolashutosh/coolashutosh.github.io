from __future__ import annotations

import hashlib
import io
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from takeout_thumbs import cli, restic


def _git(*args: str | Path) -> str:
    proc = subprocess.run(["git", *(str(a) for a in args)], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _build(fixture_info: dict[str, Any], work: Path, thumbs: Path, branch: str, passphrase: str, *extra: str) -> int:
    secret = work / f"{branch}.secret"
    secret.write_text(passphrase + "\n")
    return cli.main(
        [
            "build",
            branch,
            "--workdir",
            str(work / "w"),
            "--jobs",
            "2",
            "--backup-url",
            Path(fixture_info["backup"]).as_uri(),
            "--thumbs-url",
            thumbs.as_uri(),
            "--password-file",
            str(secret),
            *extra,
        ]
    )


def _read_catalog(thumbs: Path, branch: str, key: restic.Key, scratch: Path) -> tuple[dict[str, Any], Path]:
    clone = scratch / "clone"
    if clone.exists():
        _git("-C", clone, "pull", "-q")
    else:
        _git("clone", "-q", thumbs, clone)
    doc = restic.decode_file(restic.decrypt(key, (clone / branch / "catalog.bin").read_bytes()))
    assert isinstance(doc, dict)
    return doc, clone / branch


@pytest.fixture(scope="module")
def alice_key(fixture_info: dict[str, Any]) -> restic.Key:
    return restic.Repository(Path(fixture_info["repos"]["alice"])).unlock(fixture_info["passphrases"]["alice"])


@pytest.fixture(scope="module")
def built(
    fixture_info: dict[str, Any], alice_key: restic.Key, tmp_path_factory: pytest.TempPathFactory
) -> dict[str, Any]:
    work = tmp_path_factory.mktemp("build")
    thumbs = work / "thumbs.git"
    _git("init", "-q", "--bare", "-b", "main", thumbs)
    assert _build(fixture_info, work, thumbs, "alice", fixture_info["passphrases"]["alice-second"]) == 0
    catalog, folder = _read_catalog(thumbs, "alice", alice_key, work)
    return {"work": work, "thumbs": thumbs, "catalog": catalog, "folder": folder}


def test_items_match_the_export(built: dict[str, Any], fixture_info: dict[str, Any]) -> None:
    catalog = built["catalog"]
    items = catalog["items"]
    expected = fixture_info["expected"]["alice"]
    assert [item["name"] for item in items] == [e["name"] for e in expected]
    for item, want in zip(items, expected, strict=True):
        assert item["kind"] == want["kind"], item["name"]
        assert item["taken"] == want["taken"], item["name"]
        assert [catalog["albums"][i] for i in item["albums"]] == want["albums"], item["name"]
        assert ("motion" in item) == bool(want.get("motion")), item["name"]
        if "w" in want:
            assert (item["w"], item["h"]) == (want["w"], want["h"])
        if "desc" in want:
            assert item["desc"] == want["desc"]
    beach = next(item for item in items if item["name"] == "IMG_20230704_101500.jpg")
    assert beach["path"] == "Photos from 2023/IMG_20230704_101500.jpg"
    assert beach["people"] == ["Alice"]
    assert beach["geo"] == [36.6, -121.9]
    video = next(item for item in items if item["kind"] == "video")
    assert 2.5 < video["dur"] < 3.5
    assert video["codec"] == "h264"
    assert next(item for item in items if "motion" in item)["motion"]["codec"] == "h264"
    assert "codec" not in beach
    assert len({pack for pack, *_ in video["blobs"]}) >= 2, "the big video should span several packs"
    assert catalog["failed"] == []
    assert catalog["title"] == "alice"
    assert len(catalog["snapshots"]) == 2


def _assemble(repo_root: Path, key: restic.Key, packs: list[str], refs: list[list[Any]]) -> bytes:
    parts = []
    for pack_index, offset, length, uncompressed, blob_id in refs:
        pack = packs[pack_index]
        sealed = (repo_root / "data" / pack[:2] / pack).read_bytes()[offset : offset + length]
        plain = restic.decrypt(key, sealed)
        if uncompressed:
            plain = restic.zstd_decompress(plain, uncompressed)
        assert hashlib.sha256(plain).hexdigest() == blob_id
        parts.append(plain)
    return b"".join(parts)


def test_blob_locations_rebuild_every_original(
    built: dict[str, Any], fixture_info: dict[str, Any], alice_key: restic.Key
) -> None:
    root = Path(fixture_info["repos"]["alice"])
    staging = root.parent / "alice-work" / "staging" / "Takeout" / "Google Photos"
    catalog = built["catalog"]
    checked = 0
    for item in catalog["items"]:
        data = _assemble(root, alice_key, catalog["packs"], item["blobs"])
        assert len(data) == item["size"]
        on_disk = staging / item["path"]
        if on_disk.exists():  # old_photo.jpg exists only in the first backup run
            assert data == on_disk.read_bytes(), item["path"]
            checked += 1
        if "motion" in item:
            clip = _assemble(root, alice_key, catalog["packs"], item["motion"]["blobs"])
            assert clip == (staging / item["motion"]["path"]).read_bytes()
            assert item["motion"]["kind"] == "video"
    assert checked == len(catalog["items"]) - 1


def test_thumbnails_decrypt_to_webp(built: dict[str, Any], alice_key: restic.Key) -> None:
    catalog, folder = built["catalog"], built["folder"]
    chunk_files = {path.name for path in (folder / "chunks").iterdir()}
    assert chunk_files == set(catalog["chunks"])
    for item in catalog["items"]:
        chunk, offset, length, tw, th = item["thumb"]
        sealed = (folder / "chunks" / catalog["chunks"][chunk]).read_bytes()[offset : offset + length]
        img = Image.open(io.BytesIO(restic.decrypt(alice_key, sealed)))
        assert img.format == "WEBP"
        assert img.size == (tw, th)
        assert min(tw, th) <= 320
        if item["name"] == "IMG_20230704_101500.jpg":
            assert th > tw, "EXIF orientation 6 turns the landscape file into a portrait thumbnail"
        if item["name"] == "screenshot.png":
            assert img.mode == "RGBA"


def test_rebuilding_without_changes_reuses_everything(
    built: dict[str, Any], fixture_info: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    before = _git("--git-dir", built["thumbs"], "rev-list", "--count", "main")
    assert _build(fixture_info, built["work"], built["thumbs"], "alice", fixture_info["passphrases"]["alice"]) == 0
    assert "already up to date" in capsys.readouterr().err
    assert _git("--git-dir", built["thumbs"], "rev-list", "--count", "main") == before


def test_title_change_publishes_a_new_catalog(
    built: dict[str, Any], fixture_info: dict[str, Any], alice_key: restic.Key
) -> None:
    code = _build(
        fixture_info, built["work"], built["thumbs"], "alice", fixture_info["passphrases"]["alice"], "--title", "Alice"
    )
    assert code == 0
    catalog, folder = _read_catalog(built["thumbs"], "alice", alice_key, built["work"])
    assert catalog["title"] == "Alice"
    assert catalog["items"] == built["catalog"]["items"], "thumbnails were reused, not rebuilt"
    assert {path.name for path in (folder / "chunks").iterdir()} == set(catalog["chunks"])


def test_wrong_passphrase_publishes_nothing(fixture_info: dict[str, Any], tmp_path: Path) -> None:
    thumbs = tmp_path / "thumbs.git"
    _git("init", "-q", "--bare", "-b", "main", thumbs)
    assert _build(fixture_info, tmp_path, thumbs, "alice", fixture_info["passphrases"]["bob"]) == 2
    assert _git("--git-dir", thumbs, "for-each-ref") == ""
    assert not (tmp_path / "w" / "backup-alice" / "config").exists(), "nothing is downloaded before unlocking"


def test_a_download_that_cannot_fit_is_refused(
    fixture_info: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    thumbs = tmp_path / "thumbs.git"
    _git("init", "-q", "--bare", "-b", "main", thumbs)
    nearly_full = shutil.disk_usage(tmp_path)._replace(free=1 << 20)
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: nearly_full)
    assert _build(fixture_info, tmp_path, thumbs, "alice", fixture_info["passphrases"]["alice"]) == 1
    assert not (tmp_path / "w" / "backup-alice" / "config").exists(), "nothing is downloaded"
    assert _git("--git-dir", thumbs, "for-each-ref") == ""


def test_missing_branch_is_reported(fixture_info: dict[str, Any], tmp_path: Path) -> None:
    thumbs = tmp_path / "thumbs.git"
    _git("init", "-q", "--bare", "-b", "main", thumbs)
    assert _build(fixture_info, tmp_path, thumbs, "nobody", "x") == 1


def test_branch_names_are_checked() -> None:
    for bad in ("../x", "-x", "a b", ".hidden", ""):
        with pytest.raises(cli.UsageError):
            cli.branch_name(bad)
    assert cli.branch_name("photos/2025") == "photos/2025"


def test_two_branches_share_the_repository(built: dict[str, Any], fixture_info: dict[str, Any], tmp_path: Path) -> None:
    assert _build(fixture_info, built["work"], built["thumbs"], "bob", fixture_info["passphrases"]["bob"]) == 0
    clone = tmp_path / "clone"
    _git("clone", "-q", built["thumbs"], clone)
    assert (clone / "alice" / "catalog.bin").is_file()
    assert (clone / "bob" / "catalog.bin").is_file()
    bob_key = restic.Repository(Path(fixture_info["repos"]["bob"])).unlock(fixture_info["passphrases"]["bob"])
    bob = restic.decode_file(restic.decrypt(bob_key, (clone / "bob" / "catalog.bin").read_bytes()))
    assert [item["name"] for item in bob["items"]] == ["bob_2.jpg", "bob_1.jpg"]
    alice_sealed = (clone / "alice" / "catalog.bin").read_bytes()
    with pytest.raises(restic.IntegrityError):
        restic.decrypt(bob_key, alice_sealed)


def test_local_restic_repository_without_push(fixture_info: dict[str, Any], tmp_path: Path) -> None:
    thumbs = tmp_path / "thumbs.git"
    _git("init", "-q", "--bare", "-b", "main", thumbs)
    secret = tmp_path / "secret"
    secret.write_text(fixture_info["passphrases"]["bob"])
    code = cli.main(
        [
            "build",
            "bob",
            "--workdir",
            str(tmp_path / "w"),
            "--restic-repo",
            fixture_info["repos"]["bob"],
            "--thumbs-url",
            thumbs.as_uri(),
            "--password-file",
            str(secret),
            "--no-push",
        ]
    )
    assert code == 0
    assert _git("--git-dir", thumbs, "for-each-ref") == ""
    assert (tmp_path / "w" / "thumbnails" / "bob" / "catalog.bin").is_file()
