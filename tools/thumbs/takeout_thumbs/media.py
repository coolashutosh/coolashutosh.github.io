"""Thumbnails and basic facts (size, date taken, duration) for photos and videos."""

from __future__ import annotations

import io
from dataclasses import dataclass
from typing import Any, BinaryIO

import av
from PIL import Image, ImageOps

from takeout_thumbs.takeout import parse_exif_datetime, parse_iso_datetime

# Thumbnails are scaled so the short side is this many pixels (crisp in a grid on high-DPI screens),
# with the long side capped for panoramas.
THUMB_SHORT_SIDE = 320
THUMB_LONG_SIDE_MAX = 960
THUMB_QUALITY = 72
# Phones write a 1970 or 1904 creation time when they do not know the time.
EARLIEST_VIDEO_TIME = 946684800  # 2000-01-01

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
    codec: str | None = None  # a video's codec as FFmpeg names it (h264, hevc, vp9, av1, ...)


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


def _first_frame(container: Any, stream: Any, seconds: float) -> Any:
    """The first frame at or after about ``seconds`` (the start when seeking fails)."""
    if seconds:
        try:
            container.seek(int(seconds / stream.time_base), stream=stream, backward=True)
        except av.FFmpegError:
            container.seek(0)
    for frame in container.decode(stream):
        return frame
    raise MediaError("the video has no frames")


def video_info(source: BinaryIO) -> MediaInfo:
    """Facts and a thumbnail for a video, read from a seekable file (only the parts needed are read).

    Decoding uses the FFmpeg bundled with PyAV, in software, so it needs no system FFmpeg and no GPU.
    """
    try:
        with av.open(source, mode="r") as container:
            if not container.streams.video:
                raise MediaError("no video stream")
            stream = container.streams.video[0]
            context = stream.codec_context
            width, height, codec = context.width, context.height, context.name
            duration: float | None = None
            if container.duration:
                duration = round(container.duration / av.time_base, 2)
            elif stream.duration and stream.time_base:
                duration = round(float(stream.duration * stream.time_base), 2)
            created = container.metadata.get("creation_time") or stream.metadata.get("creation_time")
            frame = _first_frame(container, stream, 1.0 if duration and duration > 2 else 0.0)
            # The display matrix rotation, counter-clockwise like PIL's rotate (phones: -90 for portrait).
            rotation = round(getattr(frame, "rotation", 0) or 0) % 360
            image = frame.to_image()
    except MediaError:
        raise
    except Exception as exc:
        raise MediaError(f"cannot decode video: {exc}") from exc
    taken = parse_iso_datetime(created) if isinstance(created, str) else None
    if taken is not None and taken < EARLIEST_VIDEO_TIME:
        taken = None
    if rotation:
        image = image.rotate(rotation, expand=True)
    if rotation in (90, 270):
        width, height = height, width
    thumb, tw, th = _encode_thumbnail(image)
    return MediaInfo(width or tw, height or th, taken, duration, thumb, tw, th, codec or None)
