"""Load trusted Markdown instructions. Request data never chooses file names."""
import logging
import os
from pathlib import Path


_ROOT = Path(__file__).resolve().parent / "prompts"
_DEFAULTS = {p.relative_to(_ROOT).with_suffix("").as_posix(): p.read_text(encoding="utf-8-sig").strip()
             for p in _ROOT.glob("*/*.md")}
if not _DEFAULTS or not all(_DEFAULTS.values()):
    raise ValueError("Missing or empty packaged prompts.")


def prompt(name):
    """Only known fragments can be overridden. Read edits on the next request."""
    default = _DEFAULTS[name]
    directory = os.environ.get("BLUSTONE_PROMPT_DIR")
    if not directory:
        return default
    try:
        text = (Path(directory) / (name + ".md")).read_text(encoding="utf-8-sig").strip()
        if text:
            return text
    except FileNotFoundError:
        return default
    except (OSError, UnicodeError):
        pass
    logging.getLogger(__name__).warning("Invalid prompt override for %s, using packaged instructions.", name)
    return default
