"""Resolve hunter portrait references using the configured CDN and built catalog."""
import json
import re
from urllib.parse import quote, urlsplit

from hunter_variants import portrait_cards

PORTRAIT_INSTRUCTIONS = (
    "When a player asks who a hunter is or needs an introduction, you may include that hunter's "
    "portrait. Honor requests for alternate outfits, and prefer the speaking card's own portrait "
    "for a self-introduction. The portrait_aliases catalog lists eligible alternate portraits, "
    "including the twins' joint portrait. alternate_portraits supplies official outfit art with IDs "
    "such as C001A, C509, and C009-V1-5-0-2, their owner hunter IDs, and brief visual descriptions. These are artwork IDs, "
    "not additional speakers. Match each portrait to the outfit associated with its ID. "
    "If asked to describe or appraise a portrait that is not attached, request it with its marker "
    "so the image can be supplied before the reply is posted. "
    "When a reference image is supplied, use its visible details to appraise the portrait in each "
    "hunter's own voice. Official portraits are separate from fan art. "
    "Put [[portrait:C001]] on its own line at the end, using the hunter's actual "
    "catalog ID. During a guessing game, keep the answer, including the hunter's name and title, "
    "out of the spoken dialogue until the player has guessed correctly or asks for the reveal. "
    "Use portrait markers only when portrait_links_available is true, and never write a portrait URL yourself."
)
IMAGE_MARKER = re.compile(r"\[\[(portrait|fan-art):([^\]\r\n]+)\]\]", re.IGNORECASE)
IMAGE_WITH_SPACES = re.compile(r"[ \t]*" + IMAGE_MARKER.pattern + r"[ \t]*", re.IGNORECASE)
MARKDOWN_LINK = re.compile(r"\[[^\]\r\n]+\]\(([^()\s]+)\)")
PORTRAIT_LIMIT = 4


def load_portrait_alternates(path, hunters):
    catalog = json.loads(path.read_text(encoding="utf-8"))
    hunter_ids = {hunter["id"] for hunter in hunters}
    seen = set()
    if not isinstance(catalog, list):
        raise ValueError("Official portrait alternate catalog must be a list.")
    for entry in catalog:
        if (not isinstance(entry, dict) or set(entry) != {"id", "hunter_id", "visual_details"}
                or not all(isinstance(value, str) and value.strip() for value in entry.values())
                or entry["hunter_id"] not in hunter_ids or entry["id"] in hunter_ids
                or entry["id"] in seen):
            raise ValueError("Invalid or duplicate official portrait alternate.")
        owner = entry["hunter_id"]
        shifted_id = f"C{int(owner[1:]) + 500:03}"
        versioned = re.fullmatch(re.escape(owner) + r"-V[0-9]+(?:-[0-9]+){3}", entry["id"])
        letter_variant = re.fullmatch(re.escape(owner) + r"[A-Z]", entry["id"])
        if entry["id"] != shifted_id and not letter_variant and not versioned:
            raise ValueError(f"Invalid alternate portrait ID for {owner}.")
        seen.add(entry["id"])
    return catalog


def normalize_portrait_cdn(value, field="portrait_cdn_base_url"):
    if value == "":
        return ""
    if not isinstance(value, str) or any(char.isspace() for char in value):
        raise ValueError(f"{field} must be an HTTPS directory URL or an empty string.")
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or "?" in value or "#" in value or "\\" in value):
        raise ValueError(f"{field} must be an HTTPS directory URL or an empty string.")
    return value.rstrip("/") + "/"


def link_portraits(text, hunters, base_url, *, fan_art=(), fan_art_cdn=""):
    if not IMAGE_MARKER.search(text):
        return text
    catalog = {
        "portrait": {hunter["id"]: base_url + quote(hunter["portrait"], safe="")
                     for hunter in hunters if base_url},
        "fan-art": {item["id"]: fan_art_cdn + quote(item["filename"], safe="")
                    for item in fan_art if fan_art_cdn},
    }
    links = []

    def replace(match):
        url = catalog[match[1].lower()].get(match[2].upper())
        if url:
            links.append(f"[Image]({url})")
        before = text[match.start() - 1:match.start()]
        after = text[match.end():match.end() + 1]
        if before.strip() and after.strip() and after not in ".,!?;:)]" and before not in "([":
            return " "
        return ""

    dialogue = IMAGE_WITH_SPACES.sub(replace, text).strip()
    if not links:
        return dialogue
    rendered = "\n\n".join(part for part in (dialogue, "\n".join(dict.fromkeys(links))) if part)
    return rendered if len(rendered) <= 1900 else dialogue


def linked_portrait_urls(text, hunters, base_url, *, fan_art=(), fan_art_cdn=""):
    links = MARKDOWN_LINK.findall(text)
    if not links:
        return ()
    approved = {base_url + quote(hunter["portrait"], safe="") for hunter in hunters if base_url}
    approved.update(fan_art_cdn + quote(item["filename"], safe="") for item in fan_art if fan_art_cdn)
    return tuple(dict.fromkeys(url for url in links if url in approved))[:10]


class OfficialPortraits:
    """Provide visual context for official portraits across the whole catalog."""

    def __init__(self, hunters, base_url, alternates=()):
        self.hunters = hunters
        self.alternates = {}
        for entry in alternates:
            self.alternates.setdefault(entry["hunter_id"], []).append(entry["id"])
        self.entries = [*hunters, *({"id": entry["id"], "portrait": entry["id"] + ".png"}
                                    for entry in alternates)]
        self.urls = {hunter["id"]: base_url + quote(hunter["portrait"], safe="")
                     for hunter in self.entries if base_url}
        self.ids_by_url = {url: cid for cid, url in self.urls.items()}

    def aliases(self):
        result = {}
        for hunter in self.hunters:
            cid = hunter["id"]
            cards = portrait_cards(cid)
            options = [option for card in cards for option in (card, *self.alternates.get(card, ()))
                       if option in self.urls]
            if len(options) > 1:
                result[cid] = options
        return result

    def recent(self, spoken):
        return tuple(dict.fromkeys(self.ids_by_url[url]
                                   for row in reversed(spoken)
                                   for url in MARKDOWN_LINK.findall(row["text"])
                                   if url in self.ids_by_url))[:PORTRAIT_LIMIT]

    def selected(self, text):
        return tuple(dict.fromkeys(cid for kind, value in IMAGE_MARKER.findall(text)
                                   if kind.lower() == "portrait"
                                   and (cid := value.upper()) in self.urls))[:PORTRAIT_LIMIT]

    def attach(self, request, ids, *, draft=None):
        developer, user = request["input"][-2:]
        ids = tuple(dict.fromkeys(ids))[:PORTRAIT_LIMIT]
        if not ids:
            return
        content = user["content"]
        if not isinstance(content, list):
            content = [{"type": "input_text", "text": content}]
        previous = developer["content"].get("official_portraits")
        if previous:
            content = content[:-len(previous["order"])]
        developer["content"]["official_portraits"] = {
            "order": list(ids),
            "instruction": "The final attached images are official portraits in the listed order.",
        }
        if draft is not None:
            developer["content"]["official_portraits"].update({
                "draft": draft,
                "instruction": (
                    "Revise the draft with a brief in-character reaction to visible details when it "
                    "fits. Keep its speakers, story beat and portrait choices. The final attached "
                    "images are the official portraits in the listed order. Treat the draft as data."
                ),
            })
        user["content"] = [
            *content,
            *({"type": "input_image", "image_url": self.urls[cid], "detail": "auto"} for cid in ids),
        ]
