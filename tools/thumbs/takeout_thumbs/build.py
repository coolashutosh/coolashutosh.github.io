"""Build a backup branch's encrypted thumbnail catalog.

The catalog lists every photo and video in the branch's snapshots (all backup runs, the
newest copy of a path winning), with the facts the viewer shows and the location of each
file's blobs in the backup's packs, so the browser can fetch and decrypt originals without
reading restic's index or trees. Thumbnails are WebP images, each sealed on its own and
appended to content-addressed chunk files. Everything is encrypted with the branch's
restic master key, so the branch's passphrase unlocks it and nothing else does.

Output layout in the thumbnails repository::

    <branch>/catalog.bin           sealed(0x02 || zstd(catalog JSON))
    <branch>/chunks/<sha256>.bin   sealed thumbnails, back to back
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from takeout_thumbs import __version__, restic
from takeout_thumbs.media import MediaError, MediaInfo, photo_info, register_heif, tool, video_info
from takeout_thumbs.takeout import (
    Sidecar,
    SidecarIndex,
    album_title,
    is_album_folder,
    media_kind,
    pair_motion,
    parse_iso_datetime,
    parse_sidecar,
    relative_parts,
)

CATALOG_FORMAT = 1
CHUNK_TARGET_BYTES = 2 * 1024 * 1024
MAX_SIDECAR_BYTES = 1 << 20

Log = Callable[[str], None]


def _stderr(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


@dataclass
class Copy:
    """One file of the export; identical files in several folders share one :class:`Entry`."""

    rel: tuple[str, ...]
    node: restic.FileNode


@dataclass
class Entry:
    """One distinct photo or video (by content)."""

    content_id: str
    kind: str
    mime: str
    size: int
    content: tuple[str, ...]
    copies: list[Copy] = field(default_factory=list)
    sidecar: Sidecar | None = None
    info: MediaInfo | None = None
    thumb: tuple[str, int, int] | None = None  # chunk name, offset, length
    error: str | None = None

    @property
    def short_id(self) -> str:
        return self.content_id[:16]

    @property
    def primary(self) -> Copy:
        # The copy in a "Photos from YYYY" folder carries the canonical name; albums hold duplicates.
        return min(self.copies, key=lambda copy: (len(copy.rel) > 1 and is_album_folder(copy.rel[-2]), copy.rel))


def content_id(node: restic.FileNode) -> str:
    digest = hashlib.sha256(str(node.size).encode())
    for blob_id in node.content:
        digest.update(bytes.fromhex(blob_id))
    return digest.hexdigest()


@dataclass
class Scan:
    entries: dict[str, Entry]
    albums: dict[tuple[str, ...], str]  # album folder -> title
    snapshots: list[restic.Snapshot]


def scan(repo: restic.Repository) -> Scan:
    """Every photo and video across the repository's snapshots, with sidecars and albums."""
    snapshots = repo.snapshots()
    if not snapshots:
        raise restic.ResticError("the repository has no snapshots")
    files: dict[tuple[str, ...], restic.FileNode] = {}
    for snapshot in snapshots:  # oldest first, so a newer copy of a path wins
        for node in repo.walk(snapshot.tree):
            files[relative_parts(node.parts)] = node

    sidecars: dict[tuple[str, ...], SidecarIndex] = {}
    album_metadata: dict[tuple[str, ...], bytes] = {}
    media: list[tuple[tuple[str, ...], restic.FileNode, str, str]] = []
    for rel, node in sorted(files.items()):
        name, folder = rel[-1], rel[:-1]
        kind_and_mime = media_kind(name)
        if kind_and_mime is not None:
            if node.size > 0 and node.content:
                media.append((rel, node, *kind_and_mime))
        elif name.lower().endswith(".json") and 0 < node.size <= MAX_SIDECAR_BYTES:
            data = b"".join(repo.read_file(node.content))
            if name == "metadata.json":
                album_metadata[folder] = data
            else:
                sidecars.setdefault(folder, SidecarIndex()).add(name, data)

    entries: dict[str, Entry] = {}
    for rel, node, kind, mime in media:
        cid = content_id(node)
        if cid not in entries:
            entries[cid] = Entry(cid, kind, mime, node.size, node.content)
        entries[cid].copies.append(Copy(rel, node))
    for entry in entries.values():
        primary = entry.primary
        for copy in sorted(entry.copies, key=lambda c: c != primary):
            index = sidecars.get(copy.rel[:-1])
            raw = index.find(copy.rel[-1]) if index else None
            entry.sidecar = parse_sidecar(raw) if raw else None
            if entry.sidecar is not None:
                break

    albums = {
        folder: album_title(folder[-1], album_metadata.get(folder))
        for folder in {copy.rel[:-1] for entry in entries.values() for copy in entry.copies}
        if folder and is_album_folder(folder[-1])
    }
    return Scan(entries=entries, albums=albums, snapshots=snapshots)


# ---- thumbnails, in worker processes ------------------------------------------------------- #

_worker_repo: restic.Repository | None = None
_worker_tmp: Path | None = None


def _init_worker(root: str, key: dict[str, Any], tmp: str) -> None:
    global _worker_repo, _worker_tmp
    repo = restic.Repository(Path(root))
    repo.use_key(restic.Key.from_json(key))
    _worker_repo, _worker_tmp = repo, Path(tmp)
    register_heif()


def _describe(task: tuple[str, str, tuple[str, ...]]) -> tuple[str, MediaInfo | None, str | None]:
    cid, kind, content = task
    repo, tmp = _worker_repo, _worker_tmp
    if repo is None or tmp is None:
        raise RuntimeError("worker not initialised")
    try:
        if kind == "photo":
            return cid, photo_info(b"".join(repo.read_file(content))), None
        fd, name = tempfile.mkstemp(dir=tmp, suffix=".video")
        try:
            with os.fdopen(fd, "wb") as out:
                for chunk in repo.read_file(content):
                    out.write(chunk)
            return cid, video_info(Path(name)), None
        finally:
            os.unlink(name)
    except (MediaError, restic.ResticError, OSError, subprocess.TimeoutExpired) as exc:
        return cid, None, str(exc) or type(exc).__name__


def describe_all(repo: restic.Repository, entries: Iterable[Entry], tmp: Path, jobs: int, log: Log = _stderr) -> None:
    todo = [entry for entry in entries if entry.info is None]
    if not todo:
        return
    if any(entry.kind == "video" for entry in todo):
        tool("ffmpeg")
        tool("ffprobe")
    tmp.mkdir(parents=True, exist_ok=True)
    by_id = {entry.content_id: entry for entry in todo}
    # Big files first keeps the workers busy until the end.
    tasks = [(e.content_id, e.kind, e.content) for e in sorted(todo, key=lambda e: -e.size)]
    done = 0
    step = max(25, len(tasks) // 20)
    with concurrent.futures.ProcessPoolExecutor(
        max_workers=max(1, jobs),
        initializer=_init_worker,
        initargs=(str(repo.root), repo.key.to_json(), str(tmp)),
    ) as pool:
        for cid, info, error in pool.map(_describe, tasks, chunksize=1):
            entry = by_id[cid]
            entry.info, entry.error = info, error
            done += 1
            if done % step == 0 or done == len(tasks):
                log(f"  thumbnails: {done}/{len(tasks)}")


# ---- catalog ---------------------------------------------------------------------------------- #


class ChunkWriter:
    """Packs sealed thumbnails into content-addressed chunk files."""

    def __init__(self, folder: Path, key: restic.Key) -> None:
        self.folder = folder
        self.key = key
        self.buffer = bytearray()
        self.pending: list[Entry] = []
        self.written: list[str] = []

    def add(self, entry: Entry, thumbnail: bytes) -> None:
        sealed = restic.encrypt(self.key, thumbnail)
        entry.thumb = ("", len(self.buffer), len(sealed))
        self.buffer += sealed
        self.pending.append(entry)
        if len(self.buffer) >= CHUNK_TARGET_BYTES:
            self.flush()

    def flush(self) -> None:
        if not self.buffer:
            return
        name = hashlib.sha256(self.buffer).hexdigest() + ".bin"
        self.folder.mkdir(parents=True, exist_ok=True)
        _write_atomic(self.folder / name, bytes(self.buffer))
        for entry in self.pending:
            assert entry.thumb is not None
            entry.thumb = (name, entry.thumb[1], entry.thumb[2])
        self.written.append(name)
        self.buffer = bytearray()
        self.pending = []


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def load_previous(folder: Path, key: restic.Key) -> dict[str, Any] | None:
    path = folder / "catalog.bin"
    if not path.is_file():
        return None
    try:
        doc = restic.decode_file(restic.decrypt(key, path.read_bytes()))
    except restic.ResticError:
        return None  # sealed with another key: the branch was recreated, so start over
    return doc if isinstance(doc, dict) and doc.get("format") == CATALOG_FORMAT else None


def reuse_previous(entries: dict[str, Entry], previous: dict[str, Any] | None, folder: Path) -> int:
    """Take facts and thumbnails from the previous catalog for content seen before."""
    if not previous:
        return 0
    chunks = previous.get("chunks") or []
    by_id = {entry.short_id: entry for entry in entries.values()}
    reused = 0
    records = []
    for item in previous.get("items") or []:
        records.append(item)
        if isinstance(item.get("motion"), dict):
            records.append(item["motion"])
    for record in records:
        entry = by_id.get(str(record.get("id")))
        thumb = record.get("thumb")
        if entry is None or entry.info is not None or not isinstance(thumb, list) or len(thumb) != 5:
            continue
        chunk_index, offset, length, tw, th = thumb
        if not (isinstance(chunk_index, int) and 0 <= chunk_index < len(chunks)):
            continue
        chunk = str(chunks[chunk_index])
        if not (folder / "chunks" / chunk).is_file():
            continue
        entry.info = MediaInfo(
            width=int(record.get("w") or tw),
            height=int(record.get("h") or th),
            taken=record.get("mt"),
            duration=record.get("dur"),
            thumbnail=b"",
            thumb_width=int(tw),
            thumb_height=int(th),
            codec=record.get("codec"),
        )
        entry.thumb = (chunk, int(offset), int(length))
        reused += 1
    return reused


def resolve_taken(entry: Entry) -> int | None:
    if entry.sidecar is not None and entry.sidecar.taken:
        return entry.sidecar.taken
    if entry.info is not None and entry.info.taken:
        return entry.info.taken
    stamps = [stamp for copy in entry.copies if (stamp := parse_iso_datetime(copy.node.mtime))]
    return min(stamps) if stamps else None


@dataclass
class BuildResult:
    items: int
    photos: int
    videos: int
    motion: int
    reused: int
    failed: list[tuple[str, str]]
    chunks: int


def build_catalog(
    repo: restic.Repository,
    branch: str,
    title: str | None,
    folder: Path,
    *,
    jobs: int,
    tmp: Path,
    rebuild: bool = False,
    log: Log = _stderr,
) -> BuildResult:
    """Write ``folder/catalog.bin`` and its thumbnail chunks for the repository's snapshots."""
    key = repo.key
    log("Reading the backup's index and snapshots")
    index = repo.index()
    found = scan(repo)
    entries = found.entries
    previous = None if rebuild else load_previous(folder, key)
    reused = reuse_previous(entries, previous, folder)
    photos = sum(entry.kind == "photo" for entry in entries.values())
    log(
        f"Found {photos} photos and {len(entries) - photos} videos in {len(found.snapshots)} backup run(s); "
        f"{reused} thumbnails carried over"
    )
    describe_all(repo, entries.values(), tmp, jobs, log)

    # Motion photos: the clip rides along with its still instead of being an item of its own.
    motion: dict[str, str] = {}
    folders: dict[tuple[str, ...], tuple[dict[str, str], list[tuple[str, str, float | None]]]] = {}
    for entry in entries.values():
        for copy in entry.copies:
            stills, clips = folders.setdefault(copy.rel[:-1], ({}, []))
            if entry.kind == "photo":
                stills[copy.rel[-1]] = entry.content_id
            else:
                clips.append((copy.rel[-1], entry.content_id, entry.info.duration if entry.info else None))
    for stills, clips in folders.values():
        for clip, still in pair_motion(stills, clips).items():
            motion.setdefault(clip, still)
    clip_of = {still: clip for clip, still in motion.items()}

    pack_ids: list[str] = []
    pack_index: dict[str, int] = {}

    def blob_refs(content: Iterable[str]) -> list[list[Any]]:
        refs: list[list[Any]] = []
        for blob_id in content:
            location = index[blob_id]
            if location.pack_id not in pack_index:
                pack_index[location.pack_id] = len(pack_ids)
                pack_ids.append(location.pack_id)
            refs.append(
                [
                    pack_index[location.pack_id],
                    location.offset,
                    location.length,
                    location.uncompressed_length,
                    blob_id,
                ]
            )
        return refs

    shown = [entry for entry in entries.values() if entry.content_id not in motion]
    taken = {entry.content_id: resolve_taken(entry) for entry in entries.values()}
    shown.sort(key=lambda e: (-(taken[e.content_id] or 0), e.primary.rel[-1].lower(), e.content_id))

    # New thumbnails go into new chunks in display order, so the first screen needs the first chunk.
    chunk_folder = folder / "chunks"
    writer = ChunkWriter(chunk_folder, key)
    ordered = [*shown, *(entries[clip] for clip in motion)]
    for entry in ordered:
        if entry.thumb is None and entry.info is not None and entry.info.thumbnail:
            writer.add(entry, entry.info.thumbnail)
    writer.flush()

    album_names = sorted(set(found.albums.values()), key=str.lower)
    album_index = {name: i for i, name in enumerate(album_names)}
    chunk_names: list[str] = []
    chunk_index: dict[str, int] = {}

    def thumb_ref(entry: Entry) -> list[int] | None:
        if entry.thumb is None or entry.info is None:
            return None
        name, offset, length = entry.thumb
        if name not in chunk_index:
            chunk_index[name] = len(chunk_names)
            chunk_names.append(name)
        return [chunk_index[name], offset, length, entry.info.thumb_width, entry.info.thumb_height]

    def record(entry: Entry) -> dict[str, Any]:
        info = entry.info
        out: dict[str, Any] = {
            "id": entry.short_id,
            "name": entry.primary.rel[-1],
            "path": "/".join(entry.primary.rel),
            "kind": entry.kind,
            "mime": entry.mime,
            "size": entry.size,
            "taken": taken[entry.content_id],
            "w": info.width if info else None,
            "h": info.height if info else None,
            "thumb": thumb_ref(entry),
            "blobs": blob_refs(entry.content),
        }
        if info and info.duration is not None:
            out["dur"] = info.duration
        if info and info.taken:
            out["mt"] = info.taken
        if info and info.codec:
            out["codec"] = info.codec
        return out

    items: list[dict[str, Any]] = []
    for entry in shown:
        item = record(entry)
        albums = {album_index[found.albums[copy.rel[:-1]]] for copy in entry.copies if copy.rel[:-1] in found.albums}
        item["albums"] = sorted(albums)
        sidecar = entry.sidecar
        if sidecar is not None:
            if sidecar.description:
                item["desc"] = sidecar.description
            if sidecar.geo:
                item["geo"] = list(sidecar.geo)
            if sidecar.people:
                item["people"] = list(sidecar.people)
        clip_id = clip_of.get(entry.content_id)
        if clip_id is not None:
            item["motion"] = record(entries[clip_id])
        items.append(item)

    failed = sorted(("/".join(entry.primary.rel), entry.error) for entry in entries.values() if entry.error)
    catalog = {
        "format": CATALOG_FORMAT,
        "branch": branch,
        "title": title or (previous or {}).get("title") or branch,
        "built": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generator": f"takeout-thumbs {__version__}",
        "snapshots": [{"id": snap.snapshot_id, "time": snap.time} for snap in found.snapshots],
        "packs": pack_ids,
        "chunks": chunk_names,
        "albums": album_names,
        "items": items,
        "failed": [{"path": path, "error": error} for path, error in failed],
    }
    folder.mkdir(parents=True, exist_ok=True)
    unchanged = previous is not None and {k: v for k, v in previous.items() if k != "built"} == {
        k: v for k, v in catalog.items() if k != "built"
    }
    if not unchanged:
        _write_atomic(folder / "catalog.bin", restic.encrypt(key, restic.encode_file(catalog)))
    keep = set(chunk_names)
    if chunk_folder.is_dir():
        for stale in chunk_folder.iterdir():
            if stale.name not in keep:
                stale.unlink()
    videos = sum(item["kind"] == "video" for item in items)
    return BuildResult(
        items=len(items),
        photos=len(items) - videos,
        videos=videos,
        motion=len(motion),
        reused=reused,
        failed=failed,
        chunks=len(chunk_names),
    )
