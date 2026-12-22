"""Make sense of a Google Takeout export: which files are photos or videos, their sidecars and albums.

Takeout writes each photo or video next to a JSON sidecar holding the time it was taken, its
description, location and the people in it. The sidecar's name is the media name plus
``.supplemental-metadata.json`` (older exports: plus ``.json``), cut to 51 characters, with a
duplicate counter such as ``(1)`` moved to the end. Files appear once in a ``Photos from YYYY``
folder and again in every album folder that holds them.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

IMAGE_TYPES = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "jfif": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
    "heic": "image/heic",
    "heif": "image/heif",
    "avif": "image/avif",
    "bmp": "image/bmp",
    "tif": "image/tiff",
    "tiff": "image/tiff",
}
VIDEO_TYPES = {
    "mp4": "video/mp4",
    "m4v": "video/mp4",
    "mp": "video/mp4",  # the clip of a Pixel motion photo
    "mov": "video/quicktime",
    "qt": "video/quicktime",
    "3gp": "video/3gpp",
    "3g2": "video/3gpp2",
    "webm": "video/webm",
    "mkv": "video/x-matroska",
    "avi": "video/x-msvideo",
    "wmv": "video/x-ms-wmv",
    "mpg": "video/mpeg",
    "mpeg": "video/mpeg",
    "mts": "video/mp2t",
    "m2ts": "video/mp2t",
}

YEAR_FOLDER = re.compile(r"^Photos from \d{4}$")
_SUPPLEMENTAL = "supplemental-metadata"
_COUNTER = re.compile(r"^(?P<base>.*?)(?P<counter>\(\d+\))$")
_EDITED = re.compile(r"-(edited|bearbeitet|modifi\u00e9|editado|modificato|bewerkt)$", re.IGNORECASE)
# Takeout cuts sidecar names to 51 characters; only names this long can be truncated prefixes.
_MIN_TRUNCATED_KEY = 30


def extension(name: str) -> str:
    dot = name.rfind(".")
    return name[dot + 1 :].lower() if dot > 0 else ""


def media_kind(name: str) -> tuple[str, str] | None:
    """``("photo" | "video", mime type)`` for a media file name, else None."""
    ext = extension(name)
    if ext in IMAGE_TYPES:
        return "photo", IMAGE_TYPES[ext]
    if ext in VIDEO_TYPES:
        return "video", VIDEO_TYPES[ext]
    return None


def relative_parts(parts: tuple[str, ...]) -> tuple[str, ...]:
    """A file's path inside the export: drop everything up to ``Takeout/<product folder>``."""
    for i in range(len(parts) - 2, -1, -1):
        if parts[i] == "Takeout":
            rest = parts[i + 1 :]
            return rest[1:] if len(rest) > 1 else rest
    return parts


def is_album_folder(folder: str) -> bool:
    return bool(folder) and not YEAR_FOLDER.match(folder)


def _split_counter(stem: str) -> tuple[str, str]:
    match = _COUNTER.match(stem)
    return (match["base"], match["counter"]) if match else (stem, "")


def sidecar_key(json_name: str) -> tuple[str, str] | None:
    """The media name (possibly cut short) and duplicate counter a sidecar file name refers to."""
    if not json_name.lower().endswith(".json") or json_name == "metadata.json":
        return None
    stem, counter = _split_counter(json_name[:-5])
    dot = stem.rfind(".")
    if dot > 0:
        # Whatever survived of ".supplemental-metadata", down to a lone "." for 45-character names.
        tail = stem[dot + 1 :]
        if _SUPPLEMENTAL.startswith(tail):
            stem = stem[:dot]
    if not stem:
        return None
    return stem, counter


def media_key(name: str) -> tuple[str, str]:
    """A media name without its duplicate counter, and the counter: ``a(1).jpg`` -> ``("a.jpg", "(1)")``."""
    dot = name.rfind(".")
    stem, ext = (name[:dot], name[dot:]) if dot > 0 else (name, "")
    base, counter = _split_counter(stem)
    return base + ext, counter


@dataclass(frozen=True)
class Sidecar:
    taken: int | None
    description: str
    geo: tuple[float, float] | None
    people: tuple[str, ...]
    title: str


def parse_sidecar(raw: bytes) -> Sidecar | None:
    try:
        doc = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(doc, dict):
        return None
    taken = _timestamp(doc.get("photoTakenTime")) or _timestamp(doc.get("creationTime"))
    geo = _geo(doc.get("geoData")) or _geo(doc.get("geoDataExif"))
    people = tuple(
        str(person["name"])
        for person in doc.get("people") or []
        if isinstance(person, dict) and isinstance(person.get("name"), str) and person["name"]
    )
    description = doc.get("description")
    title = doc.get("title")
    return Sidecar(
        taken=taken,
        description=description.strip() if isinstance(description, str) else "",
        geo=geo,
        people=people,
        title=title if isinstance(title, str) else "",
    )


def _timestamp(value: Any) -> int | None:
    if not isinstance(value, dict):
        return None
    try:
        stamp = int(str(value.get("timestamp", "")).strip())
    except ValueError:
        return None
    # Photos taken before 1970 have negative times; 0 means Google does not know.
    return stamp if stamp != 0 else None


def _geo(value: Any) -> tuple[float, float] | None:
    if not isinstance(value, dict):
        return None
    try:
        lat, lon = float(value.get("latitude", 0)), float(value.get("longitude", 0))
    except (TypeError, ValueError):
        return None
    if (lat, lon) == (0.0, 0.0) or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return round(lat, 6), round(lon, 6)


@dataclass
class SidecarIndex:
    """The sidecars of one folder, looked up by media name."""

    by_key: dict[tuple[str, str], bytes] = field(default_factory=dict)

    def add(self, json_name: str, raw: bytes) -> None:
        key = sidecar_key(json_name)
        if key is not None:
            self.by_key.setdefault(key, raw)

    def find(self, media_name: str) -> bytes | None:
        base, counter = media_key(media_name)
        candidates = [base]
        dot = base.rfind(".")
        stem, ext = (base[:dot], base[dot:]) if dot > 0 else (base, "")
        unedited = _EDITED.sub("", stem)
        if unedited != stem:
            candidates.append(unedited + ext)
        for name in candidates:
            if (name, counter) in self.by_key:
                return self.by_key[(name, counter)]
            # Cut short by Takeout: the longest stored prefix wins.
            for length in range(len(name) - 1, _MIN_TRUNCATED_KEY - 1, -1):
                found = self.by_key.get((name[:length], counter))
                if found is not None:
                    return found
        # Some exports name the sidecar after the stem only (IMG_1.json for IMG_1.jpg).
        return self.by_key.get((stem, counter))


def album_title(folder: str, metadata: bytes | None) -> str:
    """An album's display name: its metadata.json title, else the folder name."""
    if metadata:
        try:
            doc = json.loads(metadata)
        except (ValueError, UnicodeDecodeError):
            doc = None
        if isinstance(doc, dict) and isinstance(doc.get("title"), str) and doc["title"].strip():
            return str(doc["title"]).strip()
    return folder


def parse_exif_datetime(value: str, offset: str | None = None) -> int | None:
    """EXIF ``YYYY:MM:DD HH:MM:SS`` (with an optional ``+HH:MM`` offset) as epoch seconds; UTC without one."""
    text = value.strip().replace("\x00", "")
    try:
        stamp = datetime.strptime(text[:19], "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None
    suffix = "+00:00"
    if offset and re.fullmatch(r"[+-]\d{2}:\d{2}", offset.strip()):
        suffix = offset.strip()
    try:
        return int(datetime.fromisoformat(stamp.isoformat() + suffix).timestamp())
    except ValueError:
        return None


def parse_iso_datetime(value: str) -> int | None:
    """An ISO 8601 timestamp (restic mtimes, ffprobe creation_time) as epoch seconds."""
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # restic writes nanoseconds; fromisoformat accepts at most microseconds.
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.now().astimezone().tzinfo)
    stamp = int(moment.timestamp())
    return stamp if stamp > 0 else None


def pair_motion(
    photos: Mapping[str, str],
    videos: Iterable[tuple[str, str, float | None]],
    max_live_seconds: float = 4.0,
) -> dict[str, str]:
    """Match motion clips to their stills within one folder.

    ``photos`` maps photo names to ids; ``videos`` yields ``(name, id, duration)``. A Pixel clip
    ``X.MP`` belongs to ``X.MP.jpg``; a short clip ``IMG_1.MOV`` belongs to ``IMG_1.HEIC``
    (Live Photos). Returns video id -> photo id.
    """
    by_name = {name.lower(): ident for name, ident in photos.items()}
    by_stem: dict[str, str] = {}
    for name, ident in photos.items():
        dot = name.rfind(".")
        by_stem.setdefault((name[:dot] if dot > 0 else name).lower(), ident)
    taken: set[str] = set()
    pairs: dict[str, str] = {}
    for name, ident, duration in videos:
        lower = name.lower()
        photo = next(
            (by_name[lower + ext] for ext in (".jpg", ".jpeg", ".heic", ".heif") if lower + ext in by_name), None
        )
        if photo is None and duration is not None and duration <= max_live_seconds:
            dot = lower.rfind(".")
            photo = by_stem.get(lower[:dot] if dot > 0 else lower)
        if photo is not None and photo not in taken:
            taken.add(photo)
            pairs[ident] = photo
    return pairs
