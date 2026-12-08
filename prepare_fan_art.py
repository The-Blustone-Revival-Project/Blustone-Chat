"""Prepare small WebP copies of approved fan art without modifying the originals."""
import argparse
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
DEFAULT_MAX_EDGE = 1200
DEFAULT_MAX_KIB = 160


def encode_art(path, max_edge, max_bytes):
    with Image.open(path) as source:
        if getattr(source, "is_animated", False):
            raise ValueError(f"Use a still image for {path.name}.")
        oriented = ImageOps.exif_transpose(source)
        alpha = "A" in oriented.getbands() or "transparency" in oriented.info
        image = oriented.convert("RGBA" if alpha else "RGB")
    image.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
    while True:
        for quality in (86, 80, 74, 68):
            output = BytesIO()
            image.save(output, "WEBP", quality=quality, method=6)
            if output.tell() <= max_bytes:
                return output.getvalue(), image.size
        if max(image.size) <= 320:
            raise ValueError(f"{path.name} exceeds the byte limit even at {image.width}×{image.height}.")
        next_edge = max(320, int(max(image.size) * 0.85))
        image.thumbnail((next_edge, next_edge), Image.Resampling.LANCZOS)


def prepare(source, output, max_edge, max_kib):
    if source.resolve() == output.resolve():
        raise ValueError("Use a separate output directory.")
    images = [path for path in sorted(source.iterdir()) if path.is_file() and not path.is_symlink()
              and path.suffix.lower() in IMAGE_SUFFIXES]
    names = {path.stem.casefold() for path in images}
    if len(names) != len(images):
        raise ValueError("Two source images share a filename stem. Give them distinct names.")
    output.mkdir(parents=True, exist_ok=True)
    original_total = prepared_total = 0
    for path in images:
        try:
            data, size = encode_art(path, max_edge, max_kib * 1024)
        except OSError as error:
            raise ValueError(f"Could not read {path.name}. Make sure the source image is available locally.") from error
        destination = output / path.with_suffix(".webp").name
        if destination.exists():
            if destination.read_bytes() != data:
                raise ValueError(f"Output exists with different content: {destination.name}")
        else:
            with destination.open("xb") as file:
                file.write(data)
        original_total += path.stat().st_size
        prepared_total += len(data)
        print(f"{destination.name} {size[0]}x{size[1]} {len(data) / 1024:.1f} KiB")
    print(f"{len(images)} images: {original_total / 1024:.1f} KiB input, {prepared_total / 1024:.1f} KiB output.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--max-edge", type=int, default=DEFAULT_MAX_EDGE)
    parser.add_argument("--max-kib", type=int, default=DEFAULT_MAX_KIB)
    args = parser.parse_args()
    if args.max_edge < 1 or args.max_kib < 1:
        parser.error("Image size limits must be positive integers.")
    prepare(args.source, args.output, args.max_edge, args.max_kib)
