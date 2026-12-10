"""Resolve special-move video markers against the curated YouTube playlist."""
import json
import re

ATTACK_VIDEO_INSTRUCTIONS = (
    "If a player wants to see a hunter's attack or a demonstration would help the exchange, call "
    "find_attack_video with the exact hunter ID from the catalog. If a clip is available, use "
    "the returned marker at the end of the reply. If none is available, say so when relevant. "
    "Treat the clip as an optional illustration. Do not invent video links or claim to have watched it."
)
ATTACK_VIDEO_TOOL = {
    "type": "function", "name": "find_attack_video", "strict": True,
    "description": "Find the official special-move clip for one hunter or gameplay card.",
    "parameters": {
        "type": "object", "properties": {"hunter_id": {"type": "string", "pattern": "^C[0-9]{3}$"}},
        "required": ["hunter_id"], "additionalProperties": False,
    },
}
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


def finish_attack_reply(output, selected, *, ensemble):
    """Use only a clip approved for this reply, and keep its link when a draft omits it."""
    if selected is None and not ATTACK_MARKER.search(output):
        return output
    reply = json.loads(output) if ensemble else {"lines": [{"text": output}]}
    rows = reply["lines"]
    marker = f"[[attack:{selected}]]" if selected else None
    chosen = next((row for row in rows if marker and marker.casefold() in row["text"].casefold()), rows[0])
    for row in rows:
        row["text"] = ATTACK_MARKER.sub(" ", row["text"]).strip()
    if marker:
        text = chosen["text"][:1780].rstrip()
        chosen["text"] = marker if text.rstrip(".").upper() == "PASS" else f"{text}\n{marker}".strip()
    if ensemble:
        return json.dumps(reply, ensure_ascii=False)
    return chosen["text"]
