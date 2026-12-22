"""Thumbnails and basic facts (size, date taken, duration) for photos and videos."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from takeout_thumbs.takeout import parse_exif_datetime, parse_iso_datetime

# Thumbnails are scaled so the short side is this many pixels (crisp in a grid on high-DPI screens),
# with the long side capped for panoramas.
THUMB_SHORT_SIDE = 320
THUMB_LONG_SIDE_MAX = 960
THUMB_QUALITY = 72
VIDEO_TIMEOUT_SECONDS = 300

Image.MAX_IMAGE_PIXELS = 1_000_000_000  # personal panoramas are trusted input

_HEIF_REGISTERED = False


def register_heif() -> None:
    global _HEIF_REGISTERED  # noqa: PLW0603
    if not _HEIF_REGISTERED:
        try:
            import pillow_heif  # noqa: PLC0415

            pillow_heif.register_heif_opener()
        except ImportError:  # pragma: no cover - pillow-heif is a declared dependency
            pass
        _HEIF_REGISTERED = True


class MediaError(Exception):
    """A file could not be decoded."""


@dataclass
class MediaInfo:
    width: int
    height: int
    taken: int | None
    duration: float | None
    thumbnail: bytes
    thumb_width: int
    thumb_height: int
    codec: str | None = None  # a video's codec as ffprobe names it (h264, hevc, vp9, av1, ...)


def _thumb_size(width: int, height: int) -> tuple[int, int]:
    short = min(width, height)
    scale = min(1.0, THUMB_SHORT_SIDE / short) if short else 1.0
    long_side = max(width, height) * scale
    if long_side > THUMB_LONG_SIDE_MAX:
        scale *= THUMB_LONG_SIDE_MAX / long_side
    return max(1, round(width * scale)), max(1, round(height * scale))


def _encode_thumbnail(img: Image.Image) -> tuple[bytes, int, int]:
    has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
    img = img.convert("RGBA" if has_alpha else "RGB")
    size = _thumb_size(*img.size)
    if size != img.size:
        img = img.resize(size, Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="WEBP", quality=THUMB_QUALITY, method=4)
    return out.getvalue(), img.width, img.height


def _exif_taken(img: Image.Image) -> int | None:
    try:
        exif = img.getexif()
        sub = exif.get_ifd(0x8769)
    except Exception:
        return None
    original = sub.get(0x9003) or exif.get(0x0132)
    if not isinstance(original, str):
        return None
    offset = sub.get(0x9011)
    return parse_exif_datetime(original, offset if isinstance(offset, str) else None)


def photo_info(data: bytes) -> MediaInfo:
    register_heif()
    try:
        source = Image.open(io.BytesIO(data))
        width, height = source.size
        orientation = source.getexif().get(0x0112, 1)
        taken = _exif_taken(source)
        # Decode JPEGs at reduced scale: much faster, still larger than the thumbnail.
        source.draft("RGB", (THUMB_SHORT_SIDE * 2, THUMB_SHORT_SIDE * 2))
        img = ImageOps.exif_transpose(source)
        thumb, tw, th = _encode_thumbnail(img)
    except Exception as exc:
        raise MediaError(f"cannot decode image: {exc}") from exc
    if orientation in (5, 6, 7, 8):
        width, height = height, width
    return MediaInfo(width, height, taken, None, thumb, tw, th)


def tool(name: str) -> str:
    found = shutil.which(name)
    if found is None:
        raise MediaError(f"{name} is not on PATH; it is needed for videos")
    return found


def _probe(path: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [tool("ffprobe"), "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=VIDEO_TIMEOUT_SECONDS,
        check=False,
    )
    if proc.returncode != 0:
        raise MediaError(f"ffprobe failed: {proc.stderr.decode(errors='replace').strip()[-300:]}")
    doc: dict[str, Any] = json.loads(proc.stdout or b"{}")
    return doc


def _rotation(stream: dict[str, Any]) -> int:
    for side in stream.get("side_data_list") or []:
        if "rotation" in side:
            try:
                return int(float(side["rotation"])) % 360
            except (TypeError, ValueError):
                return 0
    try:
        return int((stream.get("tags") or {}).get("rotate", 0)) % 360
    except (TypeError, ValueError):
        return 0


def _frame(path: Path, at: float) -> bytes:
    proc = subprocess.run(
        [
            tool("ffmpeg"),
            "-v",
            "error",
            "-ss",
            f"{at:.3f}",
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-vf",
            "scale='min(iw,960)':-2",
            "-f",
            "image2pipe",
            "-c:v",
            "png",
            "-",
        ],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=VIDEO_TIMEOUT_SECONDS,
        check=False,
    )
    return proc.stdout if proc.returncode == 0 else b""


def video_info(path: Path) -> MediaInfo:
    doc = _probe(path)
    streams = [s for s in doc.get("streams") or [] if s.get("codec_type") == "video"]
    if not streams:
        raise MediaError("no video stream")
    stream = streams[0]
    width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
    if _rotation(stream) in (90, 270):
        width, height = height, width
    fmt = doc.get("format") or {}
    try:
        duration: float | None = round(float(fmt.get("duration") or stream.get("duration")), 2)
    except (TypeError, ValueError):
        duration = None
    created = (fmt.get("tags") or {}).get("creation_time") or (stream.get("tags") or {}).get("creation_time")
    taken = parse_iso_datetime(created) if isinstance(created, str) else None
    # Phones write 1970 or 1904 epochs when they do not know the time.
    if taken is not None and taken < 946684800:
        taken = None
    at = 1.0 if duration and duration > 2 else 0.0
    png = _frame(path, at) or (_frame(path, 0.0) if at else b"")
    if not png:
        raise MediaError("could not extract a frame")
    try:
        thumb, tw, th = _encode_thumbnail(Image.open(io.BytesIO(png)))
    except Exception as exc:
        raise MediaError(f"cannot encode frame: {exc}") from exc
    codec = stream.get("codec_name")
    if not isinstance(codec, str):
        codec = None
    return MediaInfo(width or tw, height or th, taken, duration, thumb, tw, th, codec)
