"""Publish top-level fan art files and extend the shared fan art catalog."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import urlopen

from content_paths import CATALOG_ROOT

CATALOG = CATALOG_ROOT / "fan-art.json"
SUBSCRIPTION = "92750800-e6c6-484c-abd1-7958803ae9fd"
ACCOUNT = "vshowerresources"
CONTAINER = "chat-assets"
PREFIX = "blustone/art/characters/fan-made/"
ORIGIN = f"https://{ACCOUNT}.blob.core.windows.net/{CONTAINER}/{PREFIX}"
CDN = f"https://resources.vshower.com/{PREFIX}"
FORMATS = {".jpg": (".jpg", "image/jpeg"), ".jpeg": (".jpg", "image/jpeg"),
           ".png": (".png", "image/png"), ".webp": (".webp", "image/webp")}


def remote_matches(url, digest, mime):
    try:
        with urlopen(url, timeout=20) as response:
            if response.headers.get_content_type() != mime or hashlib.sha256(response.read()).hexdigest() != digest:
                raise ValueError(f"Unexpected image content at {url}.")
    except HTTPError as error:
        if error.code == 404:
            return False
        raise
    return True


def publish(source):
    az = shutil.which("az")
    if not az:
        raise RuntimeError("Azure CLI is required. Sign in with az login before publishing.")
    catalog = json.loads(CATALOG.read_text(encoding="utf-8")) if CATALOG.is_file() else []
    known = {item["filename"]: item for item in catalog}
    next_id = max((int(item["id"][2:]) for item in catalog), default=0) + 1
    with TemporaryDirectory(prefix="blustone-fan-art-") as stage:
        for path in sorted(source.iterdir()):
            if path.is_symlink() or not path.is_file() or path.suffix.lower() not in FORMATS:
                continue
            suffix, mime = FORMATS[path.suffix.lower()]
            if not 0 < path.stat().st_size <= 20_000_000:
                raise ValueError(f"Image must be between 1 byte and 20 MB: {path.name}")
            data = path.read_bytes()
            if (suffix == ".jpg" and not data.startswith(b"\xff\xd8\xff")
                    or suffix == ".png" and not data.startswith(b"\x89PNG\r\n\x1a\n")
                    or suffix == ".webp" and (data[:4], data[8:12]) != (b"RIFF", b"WEBP")):
                raise ValueError(f"Image type does not match extension: {path.name}")
            digest = hashlib.sha256(data).hexdigest()
            filename = f"fan-{digest[:24]}{suffix}"
            if not remote_matches(ORIGIN + filename, digest, mime):
                staged = Path(stage) / filename
                staged.write_bytes(data)
                subprocess.run([az, "storage", "blob", "upload", "--subscription", SUBSCRIPTION,
                                "--account-name", ACCOUNT, "--auth-mode", "login",
                                "--container-name", CONTAINER, "--name", PREFIX + filename,
                                "--file", str(staged), "--content-type", mime,
                                "--content-cache-control", "public, max-age=86400",
                                "--overwrite", "false", "--only-show-errors", "-o", "none"], check=True)
            if not remote_matches(CDN + filename, digest, mime):
                raise RuntimeError(f"Uploaded {filename}, but Front Door has not returned it yet. Retry to verify.")
            if filename not in known:
                title = path.stem.replace("_", " ").replace("-", " ").strip()
                item = {"id": f"FA{next_id:03}", "title": title, "filename": filename, "tags": []}
                catalog.append(item)
                known[filename] = item
                next_id += 1
                print(f"Published {path.name} as {item['id']}.")
            else:
                print(f"Verified {known[filename]['id']}.")
    rendered = json.dumps(catalog, ensure_ascii=False, indent=2) + "\n"
    if not CATALOG.is_file() or CATALOG.read_text(encoding="utf-8") != rendered:
        draft = CATALOG.with_suffix(".json.tmp")
        draft.write_text(rendered, encoding="utf-8")
        draft.replace(CATALOG)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    publish(parser.parse_args().source)
