import io

import pytest
from PIL import Image

from fedisport.domain import photos
from fedisport.domain.photos import PhotoError, process_image

from .conftest import make_jpeg


def test_input_really_carries_gps_so_the_test_means_something():
    assert Image.open(io.BytesIO(make_jpeg())).getexif().get_ifd(0x8825)


def test_location_and_camera_metadata_are_stripped():
    p = process_image(make_jpeg())
    for blob in (p.display, p.thumb):
        out = Image.open(io.BytesIO(blob))
        assert out.format == "WEBP"
        assert not out.getexif() and "exif" not in out.info and "icc_profile" not in out.info
        assert b"SERIAL-12345" not in blob and b"PhoneMaker" not in blob
    assert p.taken_at.isoformat().startswith("2026-11-14T09:30")  # read only for ordering


def test_orientation_is_applied_before_stripping():
    p = process_image(make_jpeg(200, 100, orientation=6))  # "rotate 90° clockwise"
    assert (p.width, p.height) == (100, 200)


def test_sizes():
    p = process_image(make_jpeg(4000, 3000))
    assert max(p.width, p.height) == 1600
    assert Image.open(io.BytesIO(p.thumb)).size == (400, 400)


def test_decompression_bombs_and_non_photos_are_refused(monkeypatch):
    monkeypatch.setattr(photos.Image, "MAX_IMAGE_PIXELS", 1000)
    with pytest.raises(PhotoError):
        process_image(make_jpeg(200, 200))  # 40k px against a 1k limit
    monkeypatch.undo()
    with pytest.raises(PhotoError):
        process_image(b"%PDF-1.7 not an image")
    gif = io.BytesIO()
    Image.new("RGB", (10, 10)).save(gif, "GIF")
    with pytest.raises(PhotoError, match="JPEG, PNG, WebP or HEIC"):
        process_image(gif.getvalue())
