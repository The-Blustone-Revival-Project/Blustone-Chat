"""Resolve public, localized world names without disclosing the recipient to PV."""
import asyncio
import time
import unicodedata

from pv_commands import PVUnavailable, data_of


def language_for(locale):
    return {"ja": "ja", "ko": "ko", "zh-CN": "zh", "zh-TW": "zh-hant"}.get(str(locale), "en")


def display_name(raw):
    if not isinstance(raw, str):
        return ""
    # Operator-controlled text must stay on one line, outside Markdown,
    # links, custom emoji and mentions. Delivery also disables all mentions.
    text = " ".join(raw.split())[:100]
    text = "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cf"))
    return text.translate(str.maketrans("", "", "\\`*_~[]()<>|@")).replace("://", "∶//").strip()


class WorldNames:
    """One short-lived catalog per language, regardless of subscriber count."""

    def __init__(self, pv):
        self.pv = pv
        self.cache = {}

    async def lookup(self, world, locale="en"):
        language = language_for(locale)
        until, names = self.cache.get(language, (0, {}))
        if until > time.monotonic() or self.pv is None:
            return names.get(world) or None
        try:
            result = await asyncio.wait_for(self.pv.call("GET", "/catalog?language=" + language), 5)
            if result["status"] != 200:
                raise PVUnavailable()
            rows = data_of(result)["app_srv_name_list"]
            if not isinstance(rows, list):
                raise ValueError
            names = {row["srv_id"]: display_name(row["name"]) for row in rows
                     if isinstance(row, dict) and type(row.get("srv_id")) is int}
            self.cache[language] = (time.monotonic() + 60, names)
        except (PVUnavailable, KeyError, TypeError, ValueError, TimeoutError, OSError):
            # Keep a maintenance warning deliverable during a catalog outage.
            self.cache[language] = (time.monotonic() + 10, names)
        return names.get(world) or None
