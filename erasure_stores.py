"""Inventory and erase Chat-owned stores without dropping mixed-user transcripts."""

import asyncio
from contextlib import closing
from datetime import date
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from tempfile import NamedTemporaryFile

from chat_erasure import epoch_ns
from pv_commands import snowflake_ns
from scene_logging import DEFAULT_SCENE_LOG_RETENTION, SCENE_FOLDER, TRANSCRIPT_FILES, local_entry


class ExportReviewRequired(RuntimeError):
    """A tracked export could not be removed with the current Discord authority."""


def explicit_id(content, subject):
    return re.search(r"(?<!\d)" + re.escape(subject) + r"(?!\d)", content) is not None


def read_rows(path):
    if local_entry(path, stat.S_ISREG) is None:
        return [], path.exists() or path.is_symlink()
    rows, unresolved = [], False
    with path.open(encoding="utf-8", errors="surrogateescape", newline="") as source:
        for line in source:
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError
            except ValueError:
                row = None
                unresolved = True
            rows.append((line, row))
    return rows, unresolved


def replace_rows(path, lines, lease):
    temp = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".erasure-", delete=False) as output:
            temp = Path(output.name)
            os.chmod(temp, stat.S_IMODE(path.stat().st_mode))
            output.writelines(line.encode("utf-8", errors="surrogateescape") for line in lines)
            output.flush()
            os.fsync(output.fileno())
        lease.check()
        os.replace(temp, path)
        if os.name != "nt":
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def erase_scene(folder, subject, cutoff, lease):
    # A crash before atomic replacement can leave a private staging copy. The journal
    # lock excludes active writers while staging copies from prior attempts are removed.
    for temp in folder.glob(".erasure-*"):
        if local_entry(temp, stat.S_ISREG):
            lease.check()
            temp.unlink()
    streams = {name: read_rows(folder / name) for name in TRANSCRIPT_FILES}
    unresolved = any(bad for _, bad in streams.values())
    prompts = streams["user-prompts.jsonl"][0]
    known_turns, affected_turns = set(), set()
    for _, row in prompts:
        if row is None:
            continue
        turn = row.get("turn_id")
        if type(turn) is not int:
            unresolved = True
            continue
        known_turns.add(turn)
        if snowflake_ns(turn) > cutoff:
            continue
        actor = row.get("discord_user_id")
        if actor == subject:
            affected_turns.add(turn)
        elif not isinstance(actor, str) or not actor.isdecimal():
            unresolved = True
    first_affected = min(affected_turns, default=None)
    ambiguous_newer = first_affected is not None and any(
        row is not None and type(row.get("turn_id")) is int and row["turn_id"] >= first_affected
        and snowflake_ns(row["turn_id"]) > cutoff and not isinstance(row.get("subject_times_ns"), dict)
        for name in ("model-requests.jsonl", "agent-replies.jsonl") for _, row in streams[name][0]
    )
    # Keep the source attribution for operator review if a newer legacy derivative
    # might contain erased context and cannot safely be changed automatically.
    unresolved |= ambiguous_newer
    # Derived streams go first so a partial run still has the original attribution.
    for name in ("model-requests.jsonl", "agent-replies.jsonl", "user-prompts.jsonl"):
        rows = streams[name][0]
        keep = []
        for line, row in rows:
            turn = row.get("turn_id") if row else None
            remove = type(turn) is int and turn in affected_turns and (name != "user-prompts.jsonl" or not ambiguous_newer)
            if row is not None and name != "user-prompts.jsonl":
                dependencies = row.get("subject_times_ns")
                if isinstance(dependencies, dict) and all(isinstance(i, str) and type(t) is int
                                                          for i, t in dependencies.items()):
                    remove |= subject in dependencies and dependencies[subject] <= cutoff
                elif (type(turn) is int and first_affected is not None and turn >= first_affected
                      and snowflake_ns(turn) <= cutoff):
                    # Legacy replies/requests can quote or encode history from an erased turn.
                    remove = True
                elif type(turn) is not int or (turn not in known_turns and snowflake_ns(turn) <= cutoff):
                    unresolved = True
            if not remove:
                if row is not None and explicit_id(line, subject) and (
                        type(turn) is not int or snowflake_ns(turn) <= cutoff):
                    unresolved = True
                keep.append(line)
        if len(keep) != len(rows):
            replace_rows(folder / name, keep, lease)
    return unresolved


def erase_transcripts(root, subject, cutoff, journal, lease):
    if root is None or (not root.exists() and not root.is_symlink()):
        return False
    if not local_entry(root, stat.S_ISDIR):
        return True
    unresolved = False
    for deployment in DEFAULT_SCENE_LOG_RETENTION:
        directory = root / deployment
        if not local_entry(directory, stat.S_ISDIR):
            unresolved |= directory.exists() or directory.is_symlink()
            continue
        for day in directory.iterdir():
            try:
                valid = date.fromisoformat(day.name).isoformat() == day.name
            except ValueError:
                valid = False
            if not valid or not local_entry(day, stat.S_ISDIR):
                unresolved = True
                continue
            for folder in day.iterdir():
                if not SCENE_FOLDER.fullmatch(folder.name) or not local_entry(folder, stat.S_ISDIR):
                    unresolved = True
                    continue
                with journal.transaction():
                    lease.check()
                    unresolved |= erase_scene(folder, subject, cutoff, lease)
    return unresolved


def erase_feedback(path, subject, cutoff, lease):
    unresolved = False
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA secure_delete=ON")
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("SELECT rowid, discord_user_id, recorded_at, original_text FROM feedback "
                          "WHERE discord_user_id IS NULL OR discord_user_id=? OR instr(original_text, ?) > 0",
                          (subject, subject))
        for rowid, actor, timestamp, original in rows.fetchall():
            try:
                occurred = epoch_ns(timestamp)
            except ValueError:
                unresolved = True
                continue
            if occurred <= cutoff:
                if actor is None or (actor != subject and explicit_id(original, subject)):
                    unresolved = True
                elif actor == subject:
                    lease.check()
                    db.execute("DELETE FROM feedback WHERE rowid=?", (rowid,))
    return unresolved


def erase_operations(path, subject, cutoff, lease):
    exports, unresolved = [], False
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA secure_delete=ON")
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("SELECT key, actor, path, body, created FROM operations")
        for key, actor, route, body, created in rows.fetchall():
            match = re.fullmatch(r"discord_(?:message_)?(\d+)(?:_nickname)?", key)
            occurred = snowflake_ns(match[1]) if match else created * 10**9
            if occurred > cutoff:
                continue
            if actor == subject:
                if not match and created == cutoff // 10**9:
                    unresolved = True
                    continue
                lease.check()
                db.execute("DELETE FROM operations WHERE key=?", (key,))
            elif explicit_id(route + " " + (body.decode(errors="replace") if isinstance(body, bytes) else body),
                             subject):
                unresolved = True
        for channel, message, actor, created in db.execute(
                "SELECT channel_id, message_id, actor, requested_ns FROM export_messages WHERE actor IS NULL OR actor=?",
                (subject,)):
            if (created if created is not None else snowflake_ns(message)) <= cutoff:
                if actor is None:
                    unresolved = True
                else:
                    exports.append((channel, message))
    return exports, unresolved


class ErasureStores:
    def __init__(self, journal, gate, scenes, feedback, facts, pv, scrub_memory, delete_export, private_gap):
        self.journal = journal
        self.gate = gate
        self.scenes = scenes
        self.feedback = feedback
        self.facts = facts
        self.pv = pv
        self.scrub_memory = scrub_memory
        self.delete_export = delete_export
        self.private_gap = private_gap

    def clean_local(self, delivery, lease):
        subject, cutoff = delivery.subject, delivery.cutoff
        unresolved = erase_transcripts(self.scenes, subject, cutoff, self.journal, lease)
        with self.journal.transaction():
            lease.check()
            unresolved |= erase_feedback(self.feedback.path, subject, cutoff, lease)
            # Free-form lore has no reliable subject attribution. Never infer from names.
            with closing(sqlite3.connect(self.facts.path)) as db:
                unresolved |= db.execute("SELECT 1 FROM facts LIMIT 1").fetchone() is not None
            exports, operations_gap = erase_operations(self.pv.operation_db, subject, cutoff, lease)
        return exports, unresolved or operations_gap or self.private_gap(subject)

    async def __call__(self, delivery, lease):
        async with self.gate.exclusive():
            result = await asyncio.to_thread(self.journal.begin, delivery, lease)
            if result:
                return None if result == "completed" else result
            lease.check()
            self.scrub_memory(delivery.subject, delivery.cutoff)
            # Keep the gate until a cancelled scan finishes; its thread may still be writing.
            scan = asyncio.create_task(asyncio.to_thread(self.clean_local, delivery, lease))
            try:
                exports, unresolved = await asyncio.shield(scan)
            except asyncio.CancelledError:
                await asyncio.gather(scan, return_exceptions=True)
                raise
            for channel, message in exports:
                lease.check()
                try:
                    await self.delete_export(channel, message)
                except ExportReviewRequired:
                    unresolved = True
                    continue
                with self.journal.transaction(), closing(sqlite3.connect(self.pv.operation_db)) as db, db:
                    lease.check()
                    db.execute("PRAGMA secure_delete=ON")
                    db.execute("DELETE FROM export_messages WHERE channel_id=? AND message_id=?", (channel, message))
            state = "manual_review_required" if unresolved else "completed"
            await asyncio.to_thread(self.journal.finish, delivery, state, lease)
            return state if unresolved else None
