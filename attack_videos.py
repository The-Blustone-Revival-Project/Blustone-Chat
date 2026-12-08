"""Resolve special-move video markers against the curated YouTube playlist."""
import json
import re

ATTACK_VIDEO_INSTRUCTIONS = (
    "If a player wants to see a hunter's attack or special move, you may share their clip using "
    "[[attack:C001]] at the end of the reply, substituting an ID from attack_video_hunters. "
    "Use the exact card ID when a costume has its own gameplay. Treat the videos as optional "
    "illustrations. Do not invent video links or claim to have watched a clip."
)
WATCH_PREFIX = "https://www.youtube.com/watch?v="
ATTACK_MARKER = re.compile(r"[ \t]*\[\[attack:([^\]\r\n]+)\]\][ \t]*", re.IGNORECASE)


def load_attack_videos(path, hunters):
    document = json.loads(path.read_text(encoding="utf-8"))
    catalog = document.get("videos") if isinstance(document, dict) else None
    if not isinstance(catalog, list):
        raise ValueError("The attack video catalog must contain a videos list.")
    hunter_ids = {row["id"] for row in hunters}
    videos = {}
    seen = set()
    for row in catalog:
        if (not isinstance(row, dict) or set(row) != {"hunter_id", "video_id", "title"}
                or not all(isinstance(value, str) and value.strip() for value in row.values())
                or row["hunter_id"] not in hunter_ids or row["hunter_id"] in videos
                or not re.fullmatch(r"[A-Za-z0-9_-]{11}", row["video_id"]) or row["video_id"] in seen):
            raise ValueError("Invalid or duplicate attack video catalog entry.")
        videos[row["hunter_id"]] = WATCH_PREFIX + row["video_id"]
        seen.add(row["video_id"])
    return videos


def link_attack_videos(text, videos):
    if not ATTACK_MARKER.search(text):
        return text
    links = [videos[cid] for match in ATTACK_MARKER.finditer(text)
             if (cid := match[1].strip().upper()) in videos]
    dialogue = ATTACK_MARKER.sub(" ", text).strip()
    # A bare watch URL gives Discord's native video preview a chance to load.
    rendered = "\n\n".join(part for part in (dialogue, "\n".join(dict.fromkeys(links))) if part)
    return rendered if len(rendered) <= 1900 else dialogue


def has_attack_video(text, videos):
    return any(line.strip() in videos for line in text.splitlines())
