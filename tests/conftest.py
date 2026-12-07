import os
from datetime import UTC, datetime, timedelta

import pytest

# Tests talk plain http to a TestClient. A deployed instance's .env (https public URL,
# hence secure cookies and https-only origin checks) must not leak into them.
os.environ["FEDISPORT_PUBLIC_URL"] = "http://localhost:8000"
os.environ["FEDISPORT_DOMAIN"] = "fedisport.test"  # a real-looking one, as handles need

# Nor anything else from it (basemaps, secrets): the suite runs on the defaults here
# exactly as in CI, where there is no .env.
from fedisport import config  # noqa: E402

config.Settings.model_config["env_file"] = None
config.get_settings.cache_clear()

from fedisport.devdata import sample_run  # noqa: E402
from fedisport.ingest.model import Sample  # noqa: E402


@pytest.fixture(autouse=True)
def _no_collection_cache(monkeypatch):
    """Live followers/following/outbox in tests, which change them and look at once; the
    minute's cache in production has its own test."""
    from fedisport.web import federation

    monkeypatch.setattr(federation, "COLLECTION_CACHE_S", 0.0)
    federation._collections.clear()


@pytest.fixture
def run():
    return sample_run()


def straight_line(n: int = 101, step_deg: float = 0.0001, dt: int = 3, ele=None) -> list[Sample]:
    """Due north from (60, 10); 0.0001° lat ≈ 11.12 m."""
    t0 = datetime(2026, 1, 1, 8, 0, tzinfo=UTC)
    return [
        Sample(
            time=t0 + timedelta(seconds=i * dt),
            lat=60 + i * step_deg,
            lon=10.0,
            ele=(ele(i) if ele else None),
            hr=140 + i % 10,
        )
        for i in range(n)
    ]


def to_gpx(samples: list[Sample], sport: str = "running") -> bytes:
    pts = "\n".join(
        f'<trkpt lat="{s.lat}" lon="{s.lon}"><ele>{s.ele or 0}</ele>'
        f"<time>{s.time.isoformat().replace('+00:00', 'Z')}</time>"
        f"<extensions><gpxtpx:TrackPointExtension><gpxtpx:hr>{s.hr}</gpxtpx:hr>"
        f"</gpxtpx:TrackPointExtension></extensions></trkpt>"
        for s in samples
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1" '
        'xmlns:gpxtpx="http://www.garmin.com/xmlschemas/TrackPointExtension/v1">'
        f"<trk><name>Test</name><type>{sport}</type><trkseg>{pts}</trkseg></trk></gpx>"
    ).encode()


def to_tcx(samples: list[Sample]) -> bytes:
    pts = "".join(
        f"<Trackpoint><Time>{s.time.isoformat().replace('+00:00', 'Z')}</Time>"
        f"<Position><LatitudeDegrees>{s.lat}</LatitudeDegrees>"
        f"<LongitudeDegrees>{s.lon}</LongitudeDegrees></Position>"
        f"<AltitudeMeters>{s.ele or 0}</AltitudeMeters>"
        f"<HeartRateBpm><Value>{s.hr}</Value></HeartRateBpm></Trackpoint>"
        for s in samples
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2">'
        f'<Activities><Activity Sport="Running"><Lap><Track>{pts}</Track></Lap></Activity>'
        "</Activities></TrainingCenterDatabase>"
    ).encode()


def make_jpeg(
    w: int = 200,
    h: int = 100,
    gps: bool = True,
    orientation: int | None = None,
    colour=(200, 80, 40),
) -> bytes:
    """A JPEG carrying the kind of metadata phones write: GPS position, camera, time."""
    import io

    from PIL import Image

    img = Image.new("RGB", (w, h), colour)
    exif = Image.Exif()
    exif[0x010F] = "PhoneMaker"  # Make
    exif[0x0110] = "Phone 15"  # Model
    exif[0xA431] = "SERIAL-12345"  # BodySerialNumber
    exif.get_ifd(0x8769)[0x9003] = "2026:11:14 09:30:00"  # DateTimeOriginal
    if gps:
        exif.get_ifd(0x8825).update({1: "N", 2: (59.0, 57.0, 36.0), 3: "E", 4: (10.0, 43.0, 48.0)})
    if orientation:
        exif[0x0112] = orientation
    buf = io.BytesIO()
    img.save(buf, "JPEG", exif=exif.tobytes())
    return buf.getvalue()
