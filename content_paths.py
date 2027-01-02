"""Locate the separate Blustone assets and source material checkout."""
import os
from pathlib import Path


ROOT = Path(__file__).resolve().parent
CONTENT_ROOT = Path(os.environ.get("BLUSTONE_CONTENT_DIR") or ROOT.parent / "blustone-chat-assets").resolve()
DEFINITION_ROOT = CONTENT_ROOT / "definitions"
CATALOG_ROOT = CONTENT_ROOT / "catalogs"
BUILD_ROOT = CONTENT_ROOT / "profile-build"
# Docker mounts only finished profiles. Keep checkpoints off the service host.
CHARACTER_ROOT = Path(os.environ.get("BLUSTONE_PROFILES_DIR") or BUILD_ROOT / "characters").resolve()
