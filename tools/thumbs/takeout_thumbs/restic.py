"""Read restic repositories and encrypt data the way restic does.

Only what the thumbnail builder needs is implemented: unlocking a key file with a
passphrase, decrypting and decompressing repository files (config, index, snapshots),
reading blobs out of pack files and walking snapshot trees. Repository format
versions 1 and 2 are supported; nothing here ever writes to the repository.

Encryption follows restic's design document: AES-256-CTR with a random 16-byte IV,
authenticated by Poly1305-AES over the ciphertext. A sealed message is
``IV || ciphertext || MAC``.
"""

from __future__ import annotations

import base64
import bisect
import hashlib
import hmac
import io
import json
import os
from collections import OrderedDict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import zstandard
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.poly1305 import Poly1305

IV_SIZE = 16
MAC_SIZE = 16
OVERHEAD = IV_SIZE + MAC_SIZE
# Leading byte of a compressed repository file (format version 2).
COMPRESSED_FILE_VERSION = 2
# Refuse key files whose scrypt parameters would need more memory than this.
MAX_SCRYPT_MEMORY = 1 << 30


class ResticError(Exception):
    """The repository cannot be read."""


class WrongPassphraseError(ResticError):
    """No key file in the repository opens with the given passphrase."""


class IntegrityError(ResticError):
    """Data failed its MAC or hash check."""


@dataclass(frozen=True)
class Key:
    """An encryption key and its Poly1305-AES MAC key (``k`` and ``r``)."""

    encrypt: bytes
    mac_k: bytes
    mac_r: bytes

    def __post_init__(self) -> None:
        if len(self.encrypt) != 32 or len(self.mac_k) != 16 or len(self.mac_r) != 16:
            raise ResticError("malformed key")

    def to_json(self) -> dict[str, Any]:
        """The key in restic's master-key JSON layout."""
        return {
            "encrypt": base64.b64encode(self.encrypt).decode(),
            "mac": {"k": base64.b64encode(self.mac_k).decode(), "r": base64.b64encode(self.mac_r).decode()},
        }

    @classmethod
    def from_json(cls, doc: dict[str, Any]) -> Key:
        try:
            return cls(
                encrypt=base64.b64decode(doc["encrypt"]),
                mac_k=base64.b64decode(doc["mac"]["k"]),
                mac_r=base64.b64decode(doc["mac"]["r"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ResticError("malformed key") from exc


def _poly1305_key(key: Key, iv: bytes) -> bytes:
    encryptor = Cipher(algorithms.AES(key.mac_k), modes.ECB()).encryptor()
    s = encryptor.update(iv) + encryptor.finalize()
    return key.mac_r + s


def _mac(key: Key, iv: bytes, ciphertext: bytes) -> bytes:
    return Poly1305.generate_tag(_poly1305_key(key, iv), ciphertext)


def decrypt(key: Key, sealed: bytes | memoryview) -> bytes:
    """Verify and decrypt ``IV || ciphertext || MAC``."""
    data = bytes(sealed)
    if len(data) < OVERHEAD:
        raise IntegrityError("ciphertext too short")
    iv, ciphertext, tag = data[:IV_SIZE], data[IV_SIZE:-MAC_SIZE], data[-MAC_SIZE:]
    if not hmac.compare_digest(_mac(key, iv, ciphertext), tag):
        raise IntegrityError("MAC check failed")
    decryptor = Cipher(algorithms.AES(key.encrypt), modes.CTR(iv)).decryptor()
    return decryptor.update(ciphertext) + decryptor.finalize()


def encrypt(key: Key, plaintext: bytes, iv: bytes | None = None) -> bytes:
    """Encrypt and authenticate ``plaintext`` with a fresh random IV."""
    iv = os.urandom(IV_SIZE) if iv is None else iv
    if len(iv) != IV_SIZE:
        raise ResticError("IV must be 16 bytes")
    encryptor = Cipher(algorithms.AES(key.encrypt), modes.CTR(iv)).encryptor()
    ciphertext = encryptor.update(plaintext) + encryptor.finalize()
    return iv + ciphertext + _mac(key, iv, ciphertext)


def zstd_decompress(data: bytes, size_hint: int = 0) -> bytes:
    """Decompress a zstd frame, with or without a recorded content size."""
    decompressor = zstandard.ZstdDecompressor()
    try:
        if size_hint:
            return bytes(decompressor.decompress(data, max_output_size=size_hint))
        return bytes(decompressor.decompressobj().decompress(data))
    except zstandard.ZstdError as exc:
        raise IntegrityError(f"cannot decompress: {exc}") from exc


def decode_file(plaintext: bytes) -> Any:
    """Parse a decrypted repository file: plain JSON, or version byte 2 then zstd JSON."""
    if not plaintext:
        raise ResticError("empty repository file")
    first = plaintext[0]
    if first in (ord("{"), ord("[")):
        return json.loads(plaintext)
    if first == COMPRESSED_FILE_VERSION:
        return json.loads(zstd_decompress(plaintext[1:]))
    raise ResticError(f"unknown repository file version {first}")


def encode_file(doc: Any, level: int = 10) -> bytes:
    """The inverse of :func:`decode_file` for compressed (version 2) files."""
    raw = json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode()
    return bytes([COMPRESSED_FILE_VERSION]) + zstandard.ZstdCompressor(level=level).compress(raw)


def open_key_file(raw: bytes, passphrase: str) -> Key:
    """Derive the user key from ``passphrase`` and decrypt the master key it protects."""
    try:
        doc = json.loads(raw)
        kdf, n, r, p = doc["kdf"], int(doc["N"]), int(doc["r"]), int(doc["p"])
        salt = base64.b64decode(doc["salt"])
        data = base64.b64decode(doc["data"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ResticError("malformed key file") from exc
    if kdf != "scrypt":
        raise ResticError(f"unsupported key derivation {kdf!r}")
    memory = 128 * r * (n + p + 2)
    if memory > MAX_SCRYPT_MEMORY:
        raise ResticError("key file asks for too much scrypt memory")
    derived = hashlib.scrypt(passphrase.encode(), salt=salt, n=n, r=r, p=p, maxmem=memory + (64 << 20), dklen=64)
    user_key = Key(encrypt=derived[:32], mac_k=derived[32:48], mac_r=derived[48:])
    try:
        master = decrypt(user_key, data)
    except IntegrityError as exc:
        raise WrongPassphraseError("wrong passphrase") from exc
    return Key.from_json(json.loads(master))


@dataclass(frozen=True)
class BlobLocation:
    """Where a blob lives: its pack, byte range and size before compression (0 if stored raw)."""

    blob_id: str
    blob_type: str
    pack_id: str
    offset: int
    length: int
    uncompressed_length: int


@dataclass(frozen=True)
class Snapshot:
    snapshot_id: str
    time: str
    tree: str
    paths: tuple[str, ...]


@dataclass(frozen=True)
class FileNode:
    """A regular file in a snapshot: its path components and content blob ids."""

    parts: tuple[str, ...]
    size: int
    mtime: str
    content: tuple[str, ...]


class Repository:
    """A restic repository stored in a local directory (for example a git checkout)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        if not (root / "config").is_file() or not (root / "keys").is_dir():
            raise ResticError(f"{root} is not a restic repository (no config or keys)")
        self._index: dict[str, BlobLocation] | None = None
        self._key: Key | None = None

    @property
    def key(self) -> Key:
        if self._key is None:
            raise ResticError("repository is locked")
        return self._key

    def key_files(self) -> list[Path]:
        return sorted(path for path in (self.root / "keys").iterdir() if path.is_file())

    def unlock(self, passphrase: str) -> Key:
        """Open the first key file the passphrase fits and keep its master key."""
        for path in self.key_files():
            try:
                self._key = open_key_file(path.read_bytes(), passphrase)
            except WrongPassphraseError:
                continue
            self.load_config()
            return self._key
        raise WrongPassphraseError("the passphrase opens none of the repository's keys")

    def use_key(self, key: Key) -> None:
        self._key = key
        self.load_config()

    def _read_file(self, path: Path) -> Any:
        return decode_file(decrypt(self.key, path.read_bytes()))

    def load_config(self) -> dict[str, Any]:
        # The config file is never compressed; it carries the format version.
        config = json.loads(decrypt(self.key, (self.root / "config").read_bytes()))
        if not isinstance(config, dict) or config.get("version") not in (1, 2):
            raise ResticError("unsupported repository version")
        return config

    def _files(self, kind: str) -> list[Path]:
        folder = self.root / kind
        if not folder.is_dir():
            return []
        return sorted(path for path in folder.iterdir() if path.is_file())

    def _check_name(self, path: Path) -> None:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != path.name:
            raise IntegrityError(f"{path} does not match its name")

    def index(self) -> dict[str, BlobLocation]:
        """Every blob in the repository, from all index files."""
        if self._index is None:
            found: dict[str, BlobLocation] = {}
            for path in self._files("index"):
                self._check_name(path)
                doc = self._read_file(path)
                for pack in doc.get("packs", []):
                    for blob in pack.get("blobs", []):
                        found[blob["id"]] = BlobLocation(
                            blob_id=blob["id"],
                            blob_type=blob["type"],
                            pack_id=pack["id"],
                            offset=int(blob["offset"]),
                            length=int(blob["length"]),
                            uncompressed_length=int(blob.get("uncompressed_length") or 0),
                        )
            self._index = found
        return self._index

    def snapshots(self) -> list[Snapshot]:
        """All snapshots, oldest first."""
        found = []
        for path in self._files("snapshots"):
            self._check_name(path)
            doc = self._read_file(path)
            found.append(
                Snapshot(
                    snapshot_id=path.name,
                    time=str(doc["time"]),
                    tree=str(doc["tree"]),
                    paths=tuple(doc.get("paths") or ()),
                )
            )
        return sorted(found, key=lambda snap: (snap.time, snap.snapshot_id))

    def pack_path(self, pack_id: str) -> Path:
        return self.root / "data" / pack_id[:2] / pack_id

    def read_blob(self, blob_id: str) -> bytes:
        """A blob's plaintext, decompressed and checked against its id (SHA-256)."""
        location = self.index().get(blob_id)
        if location is None:
            raise ResticError(f"blob {blob_id} is not in the index")
        with self.pack_path(location.pack_id).open("rb") as pack:
            pack.seek(location.offset)
            sealed = pack.read(location.length)
        if len(sealed) != location.length:
            raise IntegrityError(f"pack {location.pack_id} is truncated")
        plaintext = decrypt(self.key, sealed)
        if location.uncompressed_length:
            plaintext = zstd_decompress(plaintext, location.uncompressed_length)
        if hashlib.sha256(plaintext).hexdigest() != blob_id:
            raise IntegrityError(f"blob {blob_id} does not match its id")
        return plaintext

    def read_file(self, content: Sequence[str]) -> Iterator[bytes]:
        for blob_id in content:
            yield self.read_blob(blob_id)

    def tree(self, tree_id: str) -> list[dict[str, Any]]:
        doc = json.loads(self.read_blob(tree_id))
        nodes = doc.get("nodes") or []
        if not isinstance(nodes, list):
            raise ResticError(f"tree {tree_id} is malformed")
        return nodes

    def walk(self, tree_id: str, prefix: tuple[str, ...] = ()) -> Iterator[FileNode]:
        """Every regular file under a tree, depth first."""
        for node in self.tree(tree_id):
            name = str(node.get("name", ""))
            if not name or name in (".", "..") or "/" in name:
                raise ResticError(f"tree {tree_id} has an invalid name {name!r}")
            kind = node.get("type")
            if kind == "dir" and node.get("subtree"):
                yield from self.walk(str(node["subtree"]), (*prefix, name))
            elif kind == "file":
                yield FileNode(
                    parts=(*prefix, name),
                    size=int(node.get("size") or 0),
                    mtime=str(node.get("mtime") or ""),
                    content=tuple(node.get("content") or ()),
                )


class BlobReader(io.RawIOBase):
    """A file of the repository as a seekable, read-only stream that decrypts only the blobs it reads.

    Readers of video containers jump to the index at the end and to a few frames, so a thumbnail
    needs a few blobs of a large video, not all of it.
    """

    def __init__(self, repo: Repository, content: Sequence[str], keep: int = 4) -> None:
        super().__init__()
        index = repo.index()
        self._repo = repo
        self._blobs = list(content)
        self._starts: list[int] = []
        position = 0
        for blob_id in self._blobs:
            location = index.get(blob_id)
            if location is None:
                raise ResticError(f"blob {blob_id} is not in the index")
            self._starts.append(position)
            position += location.uncompressed_length or (location.length - OVERHEAD)
        self._size = position
        self._position = 0
        self._keep = keep
        self._recent: OrderedDict[int, bytes] = OrderedDict()

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR:
            target = self._position + offset
        elif whence == io.SEEK_END:
            target = self._size + offset
        else:
            raise ValueError(f"invalid whence {whence}")
        if target < 0:
            raise ValueError("negative seek position")
        self._position = target
        return target

    def _blob(self, index: int) -> bytes:
        data = self._recent.get(index)
        if data is None:
            data = self._repo.read_blob(self._blobs[index])
            self._recent[index] = data
            if len(self._recent) > self._keep:
                self._recent.popitem(last=False)
        else:
            self._recent.move_to_end(index)
        return data

    def readinto(self, buffer: Any) -> int:
        view = memoryview(buffer).cast("B")
        if self._position >= self._size or not len(view):
            return 0
        index = bisect.bisect_right(self._starts, self._position) - 1
        data = self._blob(index)
        offset = self._position - self._starts[index]
        count = min(len(view), len(data) - offset)
        if count <= 0:
            raise IntegrityError(f"blob {self._blobs[index]} is shorter than the index says")
        view[:count] = data[offset : offset + count]
        self._position += count
        return count
