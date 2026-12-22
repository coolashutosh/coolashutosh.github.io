from __future__ import annotations

import io
import json
import os
import random
import subprocess
from pathlib import Path
from typing import Any

import pytest

from takeout_thumbs import restic


def _restic(repo: str, passphrase: str, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("RESTIC_")}
    env.update(RESTIC_REPOSITORY=repo, RESTIC_PASSWORD=passphrase, RESTIC_CACHE_DIR=str(Path(repo) / ".cache"))
    proc = subprocess.run(["restic", "--no-cache", *args], env=env, capture_output=True, check=True)
    return proc.stdout.decode()


@pytest.fixture(scope="module")
def alice(fixture_info: dict[str, Any]) -> restic.Repository:
    repo = restic.Repository(Path(fixture_info["repos"]["alice"]))
    repo.unlock(fixture_info["passphrases"]["alice"])
    return repo


def test_every_key_opens_the_same_master_key(fixture_info: dict[str, Any]) -> None:
    root = Path(fixture_info["repos"]["alice"])
    first = restic.Repository(root).unlock(fixture_info["passphrases"]["alice"])
    second = restic.Repository(root).unlock(fixture_info["passphrases"]["alice-second"])
    assert len(restic.Repository(root).key_files()) == 2
    assert first == second


def test_wrong_passphrase_is_refused(fixture_info: dict[str, Any]) -> None:
    root = Path(fixture_info["repos"]["alice"])
    with pytest.raises(restic.WrongPassphraseError):
        restic.Repository(root).unlock(fixture_info["passphrases"]["bob"])


def test_non_ascii_passphrase_opens(fixture_info: dict[str, Any]) -> None:
    bob = restic.Repository(Path(fixture_info["repos"]["bob"]))
    bob.unlock(fixture_info["passphrases"]["bob"])
    assert bob.load_config()["version"] == 2


def test_snapshots_match_restic(alice: restic.Repository, fixture_info: dict[str, Any]) -> None:
    listed = json.loads(
        _restic(fixture_info["repos"]["alice"], fixture_info["passphrases"]["alice"], "snapshots", "--json")
    )
    ours = alice.snapshots()
    assert [snap.snapshot_id for snap in ours] == sorted(
        (snap["id"] for snap in listed), key=lambda sid: next(s["time"] for s in listed if s["id"] == sid)
    )
    assert {snap.tree for snap in ours} == {snap["tree"] for snap in listed}


def test_index_lists_the_same_blobs_as_restic(alice: restic.Repository, fixture_info: dict[str, Any]) -> None:
    out = _restic(fixture_info["repos"]["alice"], fixture_info["passphrases"]["alice"], "list", "blobs")
    listed = {tuple(line.split()) for line in out.splitlines() if line.strip()}
    ours = {(loc.blob_type, blob_id) for blob_id, loc in alice.index().items()}
    assert ours == listed
    packs = {loc.pack_id for loc in alice.index().values()}
    assert len(packs) > 2, "the fixture should spread its data over several packs"


def test_files_read_back_byte_for_byte(alice: restic.Repository, fixture_info: dict[str, Any]) -> None:
    latest, first = alice.snapshots()[-1], alice.snapshots()[0]
    staging = Path(fixture_info["repos"]["alice"]).parent / "alice-work" / "staging"
    checked = 0
    for node in alice.walk(latest.tree):
        on_disk = Path("/", *node.parts)
        assert on_disk.is_relative_to(staging)
        assert b"".join(alice.read_file(node.content)) == on_disk.read_bytes()
        checked += 1
    assert checked >= 15
    removed = [node for node in alice.walk(first.tree) if node.parts[-1] == "old_photo.jpg"]
    assert len(removed) == 1
    dumped = subprocess.run(
        ["restic", "--no-cache", "dump", first.snapshot_id, "/" + "/".join(removed[0].parts)],
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("RESTIC_")},
            "RESTIC_REPOSITORY": fixture_info["repos"]["alice"],
            "RESTIC_PASSWORD": fixture_info["passphrases"]["alice"],
        },
        capture_output=True,
        check=True,
    ).stdout
    assert b"".join(alice.read_file(removed[0].content)) == dumped


def test_encrypt_matches_restic_for_the_same_iv(alice: restic.Repository) -> None:
    sealed = (alice.root / "config").read_bytes()
    plaintext = restic.decrypt(alice.key, sealed)
    assert restic.encrypt(alice.key, plaintext, iv=sealed[:16]) == sealed


def test_tampering_is_detected(alice: restic.Repository) -> None:
    sealed = bytearray(restic.encrypt(alice.key, b"hello"))
    assert restic.decrypt(alice.key, bytes(sealed)) == b"hello"
    for position in (0, 17, len(sealed) - 1):
        broken = bytearray(sealed)
        broken[position] ^= 1
        with pytest.raises(restic.IntegrityError):
            restic.decrypt(alice.key, bytes(broken))
    with pytest.raises(restic.IntegrityError):
        restic.decrypt(alice.key, bytes(sealed[:20]))


def test_corrupted_blob_fails_its_hash(tmp_path: Path, alice: restic.Repository) -> None:
    # Re-seal a blob's plaintext with different content under a valid MAC: only the id check can catch it.
    blob_id, location = next((b, loc) for b, loc in alice.index().items() if loc.blob_type == "data")
    copy = tmp_path / "repo"
    subprocess.run(["cp", "-r", str(alice.root), str(copy)], check=True)
    pack = restic.Repository(copy).pack_path(location.pack_id)
    pack.chmod(0o644)  # restic stores its files read-only
    data = bytearray(pack.read_bytes())
    forged = restic.encrypt(alice.key, b"x" * (location.length - restic.OVERHEAD))
    data[location.offset : location.offset + location.length] = forged
    pack.write_bytes(bytes(data))
    clone = restic.Repository(copy)
    clone.use_key(alice.key)
    with pytest.raises(restic.ResticError):
        clone.read_blob(blob_id)


def test_file_encoding_round_trips() -> None:
    doc = {"a": [1, 2, 3], "name": "\u00e9t\u00e9"}
    encoded = restic.encode_file(doc)
    assert encoded[0] == 2
    assert restic.decode_file(encoded) == doc
    assert restic.decode_file(json.dumps(doc).encode()) == doc
    with pytest.raises(restic.ResticError):
        restic.decode_file(b"\x07junk")


def test_key_json_round_trips(alice: restic.Repository) -> None:
    assert restic.Key.from_json(alice.key.to_json()) == alice.key
    with pytest.raises(restic.ResticError):
        restic.Key.from_json({"encrypt": "AAAA"})


def test_blob_reader_reads_any_range_of_a_file(alice: restic.Repository, fixture_info: dict[str, Any]) -> None:
    staging = Path(fixture_info["repos"]["alice"]).parent / "alice-work" / "staging"
    node = max(alice.walk(alice.snapshots()[-1].tree), key=lambda n: n.size)
    original = Path("/", *node.parts).read_bytes()
    assert Path("/", *node.parts).is_relative_to(staging)
    assert len(node.content) > 3, "the biggest file spans several blobs"
    raw = restic.BlobReader(alice, node.content)
    buffered = io.BufferedReader(restic.BlobReader(alice, node.content), buffer_size=1 << 16)
    assert raw.seek(0, io.SEEK_END) == len(original)
    rng = random.Random(7)
    for _ in range(200):
        start = rng.randrange(len(original))
        size = rng.choice([1, 17, 4096, 1 << 20, 3 << 20])
        raw.seek(start)
        piece = raw.read(size)
        assert piece and original[start : start + size].startswith(piece), "a raw read may stop at a blob's end"
        buffered.seek(start)
        assert buffered.read(size) == original[start : start + size]
    raw.seek(-10, io.SEEK_END)
    assert raw.read() == original[-10:]
    assert raw.read(5) == b""
    buffered.seek(0)
    assert buffered.read() == original
    with pytest.raises(ValueError):
        raw.seek(-1)
