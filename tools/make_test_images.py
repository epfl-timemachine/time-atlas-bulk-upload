#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["pillow>=10"]
# ///
"""Generate test images of a given format and size. The same arguments always give the same images."""

from __future__ import annotations

import argparse
import io
import math
import random
import re
import sys
from pathlib import Path

if sys.version_info < (3, 10):  # noqa: UP036, the check is for interpreters older than requires-python
    sys.exit("This script needs Python 3.10 or later.")

try:
    from PIL import Image
except ImportError:
    sys.exit(
        "This script needs Pillow. Run it with one of:\n"
        "  uv run tools/make_test_images.py ...\n"
        "  pipx run tools/make_test_images.py ...\n"
        "  python3 -m venv .venv && .venv/bin/pip install pillow, then .venv/bin/python tools/make_test_images.py ..."
    )

Image.MAX_IMAGE_PIXELS = None

# extension, Pillow format, save options
FORMATS = {
    "tif": ("tif", "TIFF", {}),
    "tif-lzw": ("tif", "TIFF", {"compression": "tiff_lzw"}),
    "jpg": ("jpg", "JPEG", {"quality": 90}),
    "jp2": ("jp2", "JPEG2000", {"quality_mode": "rates", "quality_layers": [20], "irreversible": True}),
    "png": ("png", "PNG", {}),
}
# width / height of a typical scanned map sheet
ASPECT = 1.2
BLOB_PIXELS = 48
CALIBRATION_SIDE = 1024
UNITS = {"": 1, "B": 1, "KB": 1000, "MB": 1000**2, "GB": 1000**3, "KIB": 1024, "MIB": 1024**2, "GIB": 1024**3}


def parse_size(text: str) -> int:
    match = re.fullmatch(r"\s*([0-9.]+)\s*([A-Za-z]*)\s*", text)
    if not match or match.group(2).upper() not in UNITS:
        raise argparse.ArgumentTypeError(f"not a size: {text}, use for example 280MB or 499MiB")
    return int(float(match.group(1)) * UNITS[match.group(2).upper()])


def parse_pixels(text: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d+)x(\d+)", text)
    if not match:
        raise argparse.ArgumentTypeError(f"not a pixel size: {text}, use for example 10700x8900")
    return int(match.group(1)), int(match.group(2))


def texture(width: int, height: int, seed: int) -> Image.Image:
    """Smooth colour patches with fine grain, which compresses about like a scan."""
    rng = random.Random(seed)
    small = (max(2, width // BLOB_PIXELS), max(2, height // BLOB_PIXELS))
    blobs = Image.frombytes("RGB", small, rng.randbytes(small[0] * small[1] * 3))
    image = blobs.resize((width, height), Image.Resampling.BICUBIC)
    grain = Image.frombytes("L", (width, height), rng.randbytes(width * height)).convert("RGB")
    return Image.blend(image, grain, 0.08)


def encoded_size(image: Image.Image, image_format: str, options: dict) -> int:
    buffer = io.BytesIO()
    image.save(buffer, image_format, **options)
    return buffer.tell()


def dimensions(target: int, kind: str, seed: int) -> tuple[int, int]:
    """Pixel size whose file comes close to the target: exact for uncompressed TIFF, estimated otherwise."""
    _, image_format, options = FORMATS[kind]
    if kind == "tif":
        overhead = encoded_size(Image.new("RGB", (1, 1)), image_format, options) - 3
        pixels = max(1, (target - overhead) // 3)
    else:
        sample = texture(CALIBRATION_SIDE, CALIBRATION_SIDE, seed)
        pixels = int(target / (encoded_size(sample, image_format, options) / CALIBRATION_SIDE**2))
        # small images compress differently from the sample, and encoding them again is cheap
        for _ in range(4):
            if pixels > CALIBRATION_SIDE**2:
                break
            width, height = shape(pixels)
            pixels = max(1, int(pixels * target / encoded_size(texture(width, height, seed), image_format, options)))
    return shape(pixels)


def shape(pixels: int) -> tuple[int, int]:
    height = max(1, round(math.sqrt(pixels / ASPECT)))
    return max(1, pixels // height), height


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="output folder")
    parser.add_argument("--format", choices=FORMATS, default="tif", help="file format (default tif, uncompressed)")
    size = parser.add_mutually_exclusive_group(required=True)
    size.add_argument("--size", type=parse_size, help="target file size, for example 280MB or 499MiB")
    size.add_argument("--pixels", type=parse_pixels, help="image size in pixels, for example 10700x8900")
    parser.add_argument("--count", type=int, default=1, help="number of images (default 1)")
    parser.add_argument("--name", default="image", help="file name prefix (default image)")
    parser.add_argument("--seed", type=int, default=1, help="change it to get other images of the same size")
    args = parser.parse_args()

    extension, image_format, options = FORMATS[args.format]
    width, height = args.pixels or dimensions(args.size, args.format, args.seed)
    args.output.mkdir(parents=True, exist_ok=True)
    digits = max(4, len(str(args.count)))
    for index in range(1, args.count + 1):
        target = args.output / f"{args.name}-{index:0{digits}d}.{extension}"
        texture(width, height, args.seed * 1_000_003 + index).save(target, image_format, **options)
        print(f"{target}  {width}x{height}  {target.stat().st_size:,} bytes", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
