from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from takeout_thumbs import takeout


@pytest.mark.parametrize(
    ("json_name", "key"),
    [
        ("IMG_1.jpg.supplemental-metadata.json", ("IMG_1.jpg", "")),
        ("IMG_1.jpg.json", ("IMG_1.jpg", "")),
        ("IMG_1.jpg.supplemental-metadata(2).json", ("IMG_1.jpg", "(2)")),
        ("IMG_1.jpg(2).json", ("IMG_1.jpg", "(2)")),
        ("PXL_20231225_080000123.MP.jpg.supplemental-metad.json", ("PXL_20231225_080000123.MP.jpg", "")),
        ("PXL_20231225_080000123.MP.jpg.s.json", ("PXL_20231225_080000123.MP.jpg", "")),
        ("a_very_long_name_that_takeout_cut_off_here_xx.json", ("a_very_long_name_that_takeout_cut_off_here_xx", "")),
        ("PXL_20200913_ffffffffffffffffffffffffffff.jpg..json", ("PXL_20200913_ffffffffffffffffffffffffffff.jpg", "")),
        ("metadata.json", None),
        ("photo.jpg", None),
    ],
)
def test_sidecar_key(json_name: str, key: tuple[str, str] | None) -> None:
    assert takeout.sidecar_key(json_name) == key


def _index(*names: str) -> takeout.SidecarIndex:
    index = takeout.SidecarIndex()
    for name in names:
        index.add(name, name.encode())
    return index


def test_sidecar_lookup_handles_counters_truncation_and_edits() -> None:
    long_media = "a_very_long_file_name_that_takeout_truncates_in_the_sidecar_name_01.jpg"
    index = _index(
        "IMG_1.jpg.supplemental-metadata.json",
        "IMG_1.jpg.supplemental-metadata(1).json",
        (long_media + ".supplemental-metadata")[:46] + ".json",
        "IMG_9.json",
    )
    assert index.find("IMG_1.jpg") == b"IMG_1.jpg.supplemental-metadata.json"
    assert index.find("IMG_1(1).jpg") == b"IMG_1.jpg.supplemental-metadata(1).json"
    assert index.find("IMG_1-edited.jpg") == b"IMG_1.jpg.supplemental-metadata.json"
    assert index.find(long_media) is not None
    assert index.find("IMG_9.jpg") == b"IMG_9.json"
    assert index.find("IMG_2.jpg") is None
    # Short names never match by prefix: IMG_1 must not claim IMG_10's sidecar.
    assert _index("IMG_1.json").find("IMG_10.jpg") is None


def test_relative_parts() -> None:
    parts = ("mnt", "w", "staging", "Takeout", "Google Photos", "Photos from 2023", "a.jpg")
    assert takeout.relative_parts(parts) == ("Photos from 2023", "a.jpg")
    assert takeout.relative_parts(("x", "Takeout", "Google Photos", "a.jpg")) == ("a.jpg",)
    assert takeout.relative_parts(("photos", "a.jpg")) == ("photos", "a.jpg")


def test_media_kind() -> None:
    assert takeout.media_kind("A.JPG") == ("photo", "image/jpeg")
    assert takeout.media_kind("clip.MP") == ("video", "video/mp4")
    assert takeout.media_kind("IMG.HEIC") == ("photo", "image/heic")
    assert takeout.media_kind("x.json") is None
    assert takeout.media_kind("noext") is None


def test_album_folders_and_titles() -> None:
    assert not takeout.is_album_folder("Photos from 2023")
    assert takeout.is_album_folder("Summer Trip")
    assert takeout.album_title("Trip_ 2023", json.dumps({"title": "Trip: 2023"}).encode()) == "Trip: 2023"
    assert takeout.album_title("Trip", b"not json") == "Trip"


def test_parse_sidecar() -> None:
    doc = {
        "title": "a.jpg",
        "description": " hi ",
        "photoTakenTime": {"timestamp": "1700000000"},
        "geoData": {"latitude": 0.0, "longitude": 0.0},
        "geoDataExif": {"latitude": 12.3456789, "longitude": -45.6},
        "people": [{"name": "Ann"}, {"name": ""}, {"x": 1}],
    }
    sidecar = takeout.parse_sidecar(json.dumps(doc).encode())
    assert sidecar == takeout.Sidecar(
        taken=1700000000, description="hi", geo=(12.345679, -45.6), people=("Ann",), title="a.jpg"
    )
    scan = takeout.parse_sidecar(
        json.dumps(
            {"photoTakenTime": {"timestamp": "-631152000"}, "creationTime": {"timestamp": "1560000000"}}
        ).encode()
    )
    assert scan is not None
    assert scan.taken == -631152000
    assert takeout.parse_sidecar(b"[]") is None
    assert takeout.parse_sidecar(b"{") is None
    assert takeout.parse_sidecar(json.dumps({"photoTakenTime": {"timestamp": "0"}}).encode()) == takeout.Sidecar(
        taken=None, description="", geo=None, people=(), title=""
    )


def test_dates() -> None:
    assert takeout.parse_exif_datetime("2022:03:01 12:00:00") == 1646136000
    assert takeout.parse_exif_datetime("2022:03:01 12:00:00", "+02:00") == 1646128800
    assert takeout.parse_exif_datetime("0000:00:00 00:00:00") is None
    assert takeout.parse_iso_datetime("2023-11-11T19:00:00.000000Z") == 1699729200
    assert takeout.parse_iso_datetime("2026-12-21T22:31:34.123456789-08:00") == int(
        datetime(2026, 12, 22, 6, 31, 34, tzinfo=UTC).timestamp()
    )
    assert takeout.parse_iso_datetime("") is None


def test_pair_motion() -> None:
    photos = {"PXL_1.MP.jpg": "p1", "IMG_2.HEIC": "p2", "IMG_3.jpg": "p3"}
    videos = [("PXL_1.MP", "v1", 2.0), ("IMG_2.MOV", "v2", 2.5), ("IMG_3.mp4", "v3", 30.0), ("other.mp4", "v4", 1.0)]
    assert takeout.pair_motion(photos, videos) == {"v1": "p1", "v2": "p2"}
