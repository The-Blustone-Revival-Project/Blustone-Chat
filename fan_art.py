"""Offer fan art to the model and advance the gallery when a reply posts it."""
from collections import deque
import json
import random
import re
from urllib.parse import quote

from portraits import linked_portrait_urls

DEFAULT_FAN_ART_LIMIT = 1
DEFAULT_VIEWED_FAN_ART_LIMIT = 5


def validate_fan_art_limit(value, field="fan_art_max_records"):
    if type(value) is not int or not 0 <= value <= 10:
        raise ValueError(f"{field} must be an integer from 0 to 10.")
    return value


def load_fan_art(path):
    if not path.is_file():
        return []
    items = json.loads(path.read_text(encoding="utf-8"))
    ids, names = set(), set()
    if not isinstance(items, list):
        raise ValueError("Fan art catalog must contain a list.")
    for item in items:
        if (not isinstance(item, dict) or set(item) != {"id", "title", "filename", "tags"}
                or not all(isinstance(item[key], str) for key in ("id", "title", "filename"))
                or not re.fullmatch(r"FA[0-9]{3,}", item["id"]) or not item["title"].strip()
                or not re.fullmatch(r"fan-[0-9a-f]{24}\.(?:jpg|png|webp)", item["filename"])
                or not isinstance(item["tags"], list)
                or not all(isinstance(tag, str) and tag.strip() for tag in item["tags"])
                or item["id"] in ids or item["filename"] in names):
            raise ValueError("Invalid or duplicate fan art catalog entry.")
        ids.add(item["id"])
        names.add(item["filename"])
    return items


class FanArtRotation:
    def __init__(self, catalog, base_url, limit=DEFAULT_FAN_ART_LIMIT,
                 viewed_limit=DEFAULT_VIEWED_FAN_ART_LIMIT):
        self.catalog = catalog
        self.base_url = base_url
        self.limit = min(limit, len(catalog)) if base_url else 0
        self.index = random.randrange(len(catalog)) if self.limit else 0
        self.seen = set()
        self.viewed = deque(maxlen=viewed_limit)
        self.positions = {item["id"]: index for index, item in enumerate(catalog)}
        self.offered = []

    def candidates(self):
        if not self.limit or len(self.seen) == len(self.catalog):
            return []
        unseen = []
        for offset in range(len(self.catalog)):
            item = self.catalog[(self.index + offset) % len(self.catalog)]
            if item["id"] not in self.seen:
                unseen.append(item)
                if len(unseen) == self.limit:
                    break
        return unseen

    def available_art(self):
        return [*self.viewed, *self.candidates()]

    def url(self, item):
        return self.base_url + quote(item["filename"], safe="")

    def attach(self, request):
        unseen = self.candidates()
        items = [*self.viewed, *unseen]
        self.offered = items
        if not items:
            return
        developer, user = request["input"][-2:]
        developer["content"]["fan_art"] = {
            "viewed": [f"[[fan-art:{item['id']}]]" for item in self.viewed],
            "unseen": [f"[[fan-art:{item['id']}]]" for item in unseen],
        }
        user["content"] = [
            {"type": "input_text", "text": user["content"]},
            *({"type": "input_image", "image_url": self.url(item), "detail": "auto"} for item in items),
        ]

    def posted(self, text):
        items = self.offered or self.available_art()
        by_url = {self.url(item): item for item in items}
        urls = linked_portrait_urls(text, (), "", fan_art=items, fan_art_cdn=self.base_url)
        for url in urls:
            item = by_url[url]
            if item["id"] not in self.seen:
                self.seen.add(item["id"])
                self.index = (self.positions[item["id"]] + 1) % len(self.catalog)
            if item in self.viewed:
                self.viewed.remove(item)
            self.viewed.append(item)
