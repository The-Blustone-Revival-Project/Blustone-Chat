"""Locate the separate Blustone assets and source material checkout."""
import os
from pathlib import Path


ROOT = Path(__file__).resolve().parent
CONTENT_ROOT = Path(os.environ.get("BLUSTONE_CONTENT_DIR") or ROOT.parent / "blustone-chat-assets").resolve()
CATALOG_ROOT = CONTENT_ROOT / "catalogs"
