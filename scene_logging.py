"""Append player prompts, model requests, and posted replies to per-scene JSONL files."""
from contextlib import nullcontext
from datetime import date, datetime, timezone
import json
import logging
import re
import sqlite3
import stat
import time
from uuid import uuid4

from chat_erasure import DISCORD_ID, subject_key
from pv_commands import snowflake_ns

log = logging.getLogger(__name__)
DEFAULT_SCENE_LOG_RETENTION = {"production": 30}
TRANSCRIPT_FILES = ("user-prompts.jsonl", "agent-replies.jsonl", "model-requests.jsonl")
SCENE_FOLDER = re.compile(r"discord-[a-f0-9]{32}")


def scene_log_retention(value):
    if (not isinstance(value, dict) or not value.keys() <= DEFAULT_SCENE_LOG_RETENTION.keys()
            or any(days is not None and (type(days) is not int or days < 1) for days in value.values())):
        raise ValueError("scene_log_retention_days must map production to positive days or null.")
    return {**DEFAULT_SCENE_LOG_RETENTION, **value}


def local_entry(path, type_check):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not type_check(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return None
    return info


def delete_expired_scene_logs(root, retention, *, now=None, journal=None):
    """Remove owned transcript files after the last write to their scene has aged out."""
    try:
        root_info = local_entry(root, stat.S_ISDIR)
    except OSError:
        log.warning("Could not access the scene log directory for cleanup.", exc_info=True)
        return 0
    if root_info is None:
        return 0
    now = int(time.time() if now is None else now)
    deleted = 0
    for deployment in DEFAULT_SCENE_LOG_RETENTION:
        days = retention.get(deployment)
        if days is None:
            continue
        cutoff = now - days * 86400
        folder = root / deployment
        try:
            if local_entry(folder, stat.S_ISDIR) is None:
                continue
            for day in folder.iterdir():
                try:
                    if date.fromisoformat(day.name).isoformat() != day.name:
                        continue
                except ValueError:
                    continue
                if local_entry(day, stat.S_ISDIR) is None:
                    continue
                for scene in day.iterdir():
                    try:
                        if SCENE_FOLDER.fullmatch(scene.name) and local_entry(scene, stat.S_ISDIR):
                            deleted += delete_expired_scene(scene, cutoff, journal=journal)
                    except sqlite3.Error:
                        # Never bypass an unavailable hold registry. Try again next hour.
                        log.warning("Transcript cleanup paused because evidence holds could not be checked.")
                        return deleted
                    except OSError:
                        log.warning("Could not remove expired transcripts for %s.", scene.name, exc_info=True)
        except FileNotFoundError:
            continue
        except OSError:
            log.warning("Could not complete scene log cleanup for %s.", deployment, exc_info=True)
    if deleted:
        log.info("Expired scene logs removed for %s scenes.", deleted)
    return deleted


def protected_scene(files, db):
    """Keep the scene together when a held participant contributed context."""
    holds = {row[0] for row in db.execute("SELECT subject_key FROM evidence_holds")}
    if not holds:
        return False
    # Older generated rows rely on prompt attribution. If the scene cannot
    # be attributed safely during a hold, defer cleanup for review.
    attributed = False
    try:
        for path in files:
            with path.open(encoding="utf-8") as stream:
                for line in stream:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        return True
                    dependencies = row.get("subject_times_ns", {})
                    if not isinstance(dependencies, dict):
                        return True
                    subjects = list(dependencies)
                    if path.name == "user-prompts.jsonl" or "discord_user_id" in row:
                        subjects.append(row.get("discord_user_id"))
                    for actor in subjects:
                        if not isinstance(actor, str) or not DISCORD_ID.fullmatch(actor):
                            return True
                        if subject_key(actor) in holds:
                            return True
                        attributed = True
    except (ValueError, RecursionError):
        return True
    return not attributed


def delete_expired_scene(scene, cutoff, *, journal=None):
    # Avoid acquiring the writer lock for recent scenes. Recheck timestamps
    # under the same lock used by transcript writers and evidence holds.
    if journal is not None:
        for name in TRANSCRIPT_FILES:
            info = local_entry(scene / name, stat.S_ISREG)
            if info and info.st_mtime > cutoff:
                return 0
    with journal.transaction() if journal is not None else nullcontext() as db:
        return expire_under_lock(scene, cutoff, db)


def expire_under_lock(scene, cutoff, db):
    files = []
    for name in TRANSCRIPT_FILES:
        path = scene / name
        info = local_entry(path, stat.S_ISREG)
        if info is None:
            if path.is_symlink() or path.exists():
                return 0
            continue
        if info.st_mtime > cutoff:
            return 0
        files.append(path)
    if not files or (db is not None and protected_scene(files, db)):
        return 0
    for path in files:
        path.unlink(missing_ok=True)
    try:
        scene.rmdir()
    except OSError:
        # A directory with other files is left in place.
        pass
    return 1


class SceneLog:
    def __init__(self, root, deployment, source, *, guild_id=None, channel_id=None, journal=None):
        self.scene_id = uuid4().hex
        self.folder = root / deployment / datetime.now(timezone.utc).date().isoformat() / f"{source}-{self.scene_id}"
        self.metadata = {"scene_id": self.scene_id, "deployment": deployment, "source": source,
                         "guild_id": guild_id, "channel_id": channel_id}
        self.sequence = 0
        self.journal = journal
        self.dependencies = {}

    def write(self, stream, turn_id, **event):
        if stream == "user-prompts":
            actor = event.get("discord_user_id")
            dependencies = {actor: snowflake_ns(turn_id)} if actor is not None else {}
        else:
            dependencies = dict(self.dependencies)
            if dependencies:
                event["subject_times_ns"] = dependencies
        self.sequence += 1
        row = {**self.metadata, "sequence": self.sequence, "turn_id": turn_id,
               "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), **event}
        try:
            guard = self.journal.write(dependencies) if self.journal is not None else nullcontext(True)
            with guard as allowed:
                if allowed:
                    self.folder.mkdir(parents=True, exist_ok=True)
                    with (self.folder / f"{stream}.jsonl").open("a", encoding="utf-8") as file:
                        file.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            log.error("Could not append %s for scene %s.", stream, self.scene_id)

    def prompt(self, turn_id, speaker, character_id, text, *, model_text=None, discord_user_id=None):
        extra = {"model_text": model_text} if model_text is not None and model_text != text else {}
        if discord_user_id is not None:
            extra["discord_user_id"] = str(discord_user_id)
        self.write("user-prompts", turn_id, speaker=speaker, addressed_character=character_id,
                   text=text, **extra)

    def model_request(self, turn_id, character_id, request):
        self.write("model-requests", turn_id, addressed_character=character_id, request=request)

    def reply(self, turn_id, character_id, speaker, text, *, message_id=None, kind="dialogue"):
        self.write("agent-replies", turn_id, character_id=character_id, speaker=speaker,
                   text=text, message_id=message_id, kind=kind)
