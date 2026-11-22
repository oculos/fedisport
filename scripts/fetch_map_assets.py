#!/usr/bin/env python3
"""Fetch the pinned, checksum-verified map assets.

    python scripts/fetch_map_assets.py <static_vendor_dir> <bin_dir>

- MapLibre GL (ES module build; same-origin module worker, so a strict CSP works)
- @protomaps/basemaps (style layers for the OpenStreetMap vector tiles)
- fonts and sprites from protomaps/basemaps-assets (self-hosted: no third-party requests)
- Inter (OFL), for the activity pictures rendered on the server (domain/card.py)
- the go-pmtiles CLI (cuts regions out of the planet file over HTTP range requests)

Nothing is unpacked unless its hash matches. Used by the Dockerfile and for local dev;
the results are not committed to git.
"""

import base64
import hashlib
import io
import shutil
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

ASSETS = {
    "maplibre": (
        "https://registry.npmjs.org/maplibre-gl/-/maplibre-gl-6.17.0.tgz",
        "sha512-2chIZwpLGenoUQOcnm9Pk4SLbA8ppNFq8jlpXiq9vcYm3Y1wJ3fc82FL0GLwBaPYJCLzPv/mC46KEupVov75rQ==",
    ),
    "basemaps": (
        "https://registry.npmjs.org/@protomaps/basemaps/-/basemaps-5.7.2.tgz",
        "sha512-K1Yk6bWdULulYg+R2QRVXx4NzJZan5YQhpejEG0c1/sXruJrfPIPZuakpf3jwAgVmjIRVQwAv+yRafDeN0aaUQ==",
    ),
    "basemaps-assets": (
        "https://codeload.github.com/protomaps/basemaps-assets/tar.gz/028c18f713baecad011301ff7a69acc39bcc2ae7",
        "sha256-57e40e8c512bd8042d0a3a251f19d0d1c8523ad963c666c3c6643bada4dc92d0",
    ),
    "inter": (
        "https://github.com/rsms/inter/releases/download/v4.1/Inter-4.1.zip",
        "sha256-9883fdd4a49d4fb66bd8177ba6625ef9a64aa45899767dde3d36aa425756b11e",
    ),
    "pmtiles": (
        "https://github.com/protomaps/go-pmtiles/releases/download/v1.31.2/go-pmtiles_1.31.2_Linux_x86_64.tar.gz",
        "sha256-3ed7dbf4ec2e6dfe5e25b6f70d1ffc932729f93c86db353bf514dd71010a312f",
    ),
}
FONTS = ("Noto Sans Regular", "Noto Sans Medium", "Noto Sans Italic")
SPRITES = ("light", "dark")


def download(name: str) -> bytes:
    url, expected = ASSETS[name]
    with urllib.request.urlopen(url, timeout=120) as r:  # noqa: S310 - pinned https URLs
        data = r.read()
    algo, want = expected.split("-", 1)
    digest = hashlib.new(algo, data).digest()
    got = base64.b64encode(digest).decode() if want.endswith("=") else digest.hex()
    if got != want:
        sys.exit(f"checksum mismatch for {name}: refusing to unpack")
    print(f"verified {name} ({len(data) / 1e6:.1f} MB)")
    return data


def fetch(name: str) -> tarfile.TarFile:
    return tarfile.open(fileobj=io.BytesIO(download(name)))


def extract(tf: tarfile.TarFile, keep, dest: Path, strip: int) -> int:
    n = 0
    for m in tf.getmembers():
        parts = m.name.split("/")[strip:]
        if not parts or not m.isfile() or not keep("/".join(parts)):
            continue
        target = dest.joinpath(*parts)
        if dest.resolve() not in target.resolve().parents:
            sys.exit(f"unsafe path in archive: {m.name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        with tf.extractfile(m) as src, open(target, "wb") as out:
            shutil.copyfileobj(src, out)
        n += 1
    return n


def main(vendor: Path, bin_dir: Path) -> None:
    vendor.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)
    keep_ml = {
        "dist/maplibre-gl.mjs",
        "dist/maplibre-gl-worker.mjs",
        "dist/maplibre-gl-shared.mjs",
        "dist/maplibre-gl.css",
        "LICENSE.txt",
    }
    extract(fetch("maplibre"), lambda p: p in keep_ml, vendor / "maplibre", strip=1)
    extract(
        fetch("basemaps"),
        lambda p: p in {"dist/basemaps.js", "LICENSE.md"},
        vendor / "basemaps",
        strip=1,
    )
    n = extract(
        fetch("basemaps-assets"),
        lambda p: (
            any(p.startswith(f"fonts/{f}/") for f in FONTS)
            or any(p.startswith(f"sprites/v4/{s}") for s in SPRITES)
            or p == "fonts/OFL.txt"
        ),
        vendor / "basemaps-assets",
        strip=1,
    )
    print(f"fonts and sprites: {n} files")
    fonts = vendor / "inter"
    fonts.mkdir(exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(download("inter"))) as z:
        for member in (
            "extras/ttf/Inter-Regular.ttf",
            "extras/ttf/Inter-SemiBold.ttf",
            "extras/ttf/InterDisplay-SemiBold.ttf",
            "LICENSE.txt",
        ):
            (fonts / member.rsplit("/", 1)[-1]).write_bytes(z.read(member))
    extract(fetch("pmtiles"), lambda p: p == "pmtiles", bin_dir, strip=0)
    (bin_dir / "pmtiles").chmod(0o755)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(Path(sys.argv[1]), Path(sys.argv[2]))
