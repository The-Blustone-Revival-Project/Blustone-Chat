"""Return only the requesting player's attributed Chat records to PV."""
import asyncio
from contextlib import closing, nullcontext
import sqlite3
import stat

import aiohttp

from chat_erasure import DISCORD_ID, QueueError, opaque
from erasure_stores import read_rows
from pv_commands import encode, PVUnavailable
from queue_notifications import NotificationQueue, TOKEN
from scene_logging import DEFAULT_SCENE_LOG_RETENTION, SCENE_FOLDER, local_entry
from service_metrics import emit


def snapshot(subject, root, feedback):
    # No replies, model inputs, inferred name matches or other speakers.
    with closing(sqlite3.connect(feedback.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        entries = [dict(row) for row in db.execute(
            "SELECT recorded_at, original_text FROM feedback WHERE discord_user_id=? ORDER BY rowid",
            (subject,))]
    prompts = []
    if root is not None and root.exists():
        if not local_entry(root, stat.S_ISDIR):
            raise OSError("Invalid transcript root")
        for deployment in DEFAULT_SCENE_LOG_RETENTION:
            directory = root / deployment
            if not local_entry(directory, stat.S_ISDIR):
                continue
            for day in directory.iterdir():
                if not local_entry(day, stat.S_ISDIR):
                    continue
                for scene in day.iterdir():
                    if not SCENE_FOLDER.fullmatch(scene.name) or not local_entry(scene, stat.S_ISDIR):
                        continue
                    rows, bad = read_rows(scene / "user-prompts.jsonl")
                    if bad:
                        raise OSError("Incomplete transcript")
                    prompts.extend({"timestamp": row.get("timestamp"), "text": row["text"]}
                                   for _, row in rows if row.get("discord_user_id") == subject
                                   and isinstance(row.get("text"), str))
    return {"feedback": entries, "authored_prompts": prompts}


class ExportWorker:
    def __init__(self, pv, root, feedback, gate, broker=None):
        self.pv, self.root, self.feedback, self.gate = pv, root, feedback.absolute(), gate
        self.broker = broker or NotificationQueue("export-chat")
        self.health = "starting"

    async def once(self):
        job = await self.broker.post("claim", {"lease_seconds": 120})
        if job is None:
            return
        if not TOKEN.fullmatch(job["id"]) or not TOKEN.fullmatch(job["lease"]):
            raise QueueError("protocol_error")
        verb = "retry"
        try:
            p = job["payload"]
            if (set(p) != {"type", "part_id", "discord_user_id"} or p["type"] != "chat.export.v1"
                    or not opaque(p["part_id"]) or not DISCORD_ID.fullmatch(p["discord_user_id"])
                    or int(p["discord_user_id"]) >= 2**64):
                raise ValueError
            async with self.gate.activity() if self.gate else nullcontext():
                data = await asyncio.to_thread(snapshot, p["discord_user_id"], self.root, self.feedback)
            body = encode({"part_id": p["part_id"], "status": "completed", "data": data})
            if len(body) > 2 << 20:
                body = encode({"part_id": p["part_id"], "status": "too_large"})
            result = await self.pv.call("POST", "/messages/export", body=body, service_queue=True)
            if result["status"] in (200, 410):
                verb = "ack"
        except (PVUnavailable, sqlite3.Error, OSError, ValueError, KeyError, TypeError):
            emit("chat_export", outcome="retry")
        await self.broker.post(f"jobs/{job['id']}/{verb}", {"lease": job["lease"]})

    async def run(self, armed):
        await armed.wait()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25),
                                         cookie_jar=aiohttp.DummyCookieJar()) as session:
            self.broker.session = session
            while True:
                try:
                    await self.once()
                    self.health = "connected"
                except (QueueError, ValueError, KeyError, TypeError):
                    self.health = "unavailable"
                    emit("chat_export", outcome="unavailable")
                await asyncio.sleep(2 if self.health == "connected" else 10)
