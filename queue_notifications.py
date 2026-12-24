"""Single-flight direct messages from the independent Blustone Queue."""
import asyncio
from contextlib import closing, nullcontext
import os
import re
import sqlite3
import ssl
from urllib.parse import urlsplit

import aiohttp

from chat_erasure import DISCORD_ID, QueueError, epoch_ns
from player_notifications import NotificationWorker
from pv_commands import PVUnavailable
from service_metrics import emit

TOKEN = re.compile(r"[a-zA-Z0-9_-]{1,128}")
PREFERENCES = {
    "account_suspended": "account_notices",
    "maintenance_entry_denied": "entry_notices",
    "maintenance_reminder": "maintenance_reminders",
}


class NotificationQueue:
    """Use the Chat consumer identity only on the configured queue origin."""

    def __init__(self):
        origin = os.environ.get("NATARA_QUEUE_ORIGIN", "")
        url = urlsplit(origin)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.path not in ("", "/") or url.query or url.fragment
                or "\\" in origin or url.port == 0):
            raise ValueError("NATARA_QUEUE_ORIGIN must be a private HTTPS origin")
        self.base = origin.rstrip("/") + "/v1/notification/"
        self.tls = ssl.create_default_context(cafile=os.environ["NATARA_QUEUE_CA"])
        self.tls.minimum_version = ssl.TLSVersion.TLSv1_3
        self.tls.load_cert_chain(os.environ["NATARA_QUEUE_CERT"], os.environ["NATARA_QUEUE_KEY"])

    async def post(self, path, body):
        try:
            async with self.session.post(self.base + path, json=body, ssl=self.tls,
                                         allow_redirects=False) as response:
                if response.status == 204:
                    return None
                if response.status == 200 and path == "claim":
                    job = await response.json()
                    if isinstance(job, dict):
                        return job
                state = {401: "invalid_credentials", 403: "forbidden", 409: "lease_lost"}
                raise QueueError(state.get(response.status, "unavailable" if response.status >= 500
                                           else "protocol_error"))
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError):
            raise QueueError("unavailable") from None


def template(payload):
    if not isinstance(payload, dict) or payload.get("type") != "notification.dm.v1":
        raise ValueError
    subject = payload.get("recipient_discord_id")
    if not isinstance(subject, str) or not DISCORD_ID.fullmatch(subject) or int(subject) >= 2**64:
        raise ValueError
    kind = payload.get("kind")
    if not isinstance(kind, str) or kind not in PREFERENCES:
        raise ValueError
    fields = {"type", "recipient_discord_id", "kind"}
    row = {"kind": kind}
    end = None
    if kind == "account_suspended":
        if "resume_at" in payload:
            fields.add("resume_at")
            end = epoch_ns(payload["resume_at"])
            row["resume_at"] = payload["resume_at"]
    else:
        fields.add("server_id")
        world = payload.get("server_id")
        if not isinstance(world, str) or not re.fullmatch("[1-9][0-9]{0,9}", world) or int(world) >= 2**31:
            raise ValueError
        row["server_name"] = "World #" + world
        if kind == "maintenance_reminder":
            fields.add("maintenance_starts_at")
            end = epoch_ns(payload["maintenance_starts_at"])
            row["maintenance_starts_at"] = payload["maintenance_starts_at"]
    if set(payload) != fields:
        raise ValueError
    return subject, row, end


class BrokerNotificationWorker(NotificationWorker):
    # A claim already waits on an empty queue.
    success_delay = 0

    def __init__(self, *args, broker=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.broker = broker or NotificationQueue()

    async def run(self, armed):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25),
                                         cookie_jar=aiohttp.DummyCookieJar()) as session:
            self.broker.session = session
            await super().run(armed)

    async def permitted(self, subject, kind, world):
        try:
            response = await self.pv.call("GET", "/players/me/notifications", actor=subject)
        except (PVUnavailable, OSError, TimeoutError):
            raise QueueError("unavailable") from None
        body = response.get("body")
        status = response.get("status")
        if status == 404 and isinstance(body, dict) and isinstance(body.get("error"), dict):
            if body["error"].get("code") == "not_linked":
                return False
        if status != 200:
            raise QueueError({401: "invalid_credentials", 403: "forbidden"}.get(status, "unavailable"))
        prefs = body.get("data") if isinstance(body, dict) else None
        key = PREFERENCES[kind]
        if not isinstance(prefs, dict) or type(prefs.get(key)) is not bool:
            raise QueueError("protocol_error")
        if kind == "maintenance_reminder":
            # With no explicit selection, PV targets the last visited world at publication.
            ids = prefs.get("server_ids")
            if not isinstance(ids, list) or any(type(i) is not int for i in ids):
                raise QueueError("protocol_error")
            if ids and int(world) not in ids:
                return False
        return prefs[key]

    async def deliver(self, job, deadline):
        try:
            subject, row, end = template(job["payload"])
        except (KeyError, ValueError, OverflowError, OSError):
            # Preserve unsupported jobs for bounded retries and dead-letter inspection.
            return "retry"
        async with self.gate.activity() if self.gate is not None else nullcontext():
            now = self.clock()
            if now >= deadline:
                raise QueueError("expired")
            if end is not None:
                if now >= end:
                    return "expired"
                deadline = min(end, deadline)
            # scheduled_ms is a due time. It cannot establish creation after an erasure.
            if self.journal and not self.journal.permitted(subject, 0):
                return "undeliverable"
            if not await self.permitted(subject, row["kind"], job["payload"].get("server_id")):
                return "undeliverable"
            return await self.send(row, subject, deadline, 0)

    async def once(self):
        job = await self.broker.post("claim", {"wait_seconds": 15, "lease_seconds": 120})
        if job is None:
            return
        for field in ("id", "lease"):
            if not isinstance(job.get(field), str) or not TOKEN.fullmatch(job[field]):
                raise QueueError("protocol_error")
        until, expires = job.get("until_ms"), job.get("expires_ms", 0)
        if (type(until) is not int or type(expires) is not int or expires < 0
                or max(until, expires) >= 2**63):
            raise QueueError("protocol_error")
        deadline = min(until, expires or until) * 1_000_000
        if deadline <= self.clock():
            raise QueueError("expired" if expires and expires <= until else "lease_lost")
        key = "queue:" + job["id"]
        with closing(sqlite3.connect(self.pv.operation_db)) as db:
            receipt = db.execute("SELECT outcome FROM notification_receipts WHERE id=?", (key,)).fetchone()
        path = "jobs/" + job["id"] + "/"
        lease = {"lease": job["lease"]}
        try:
            outcome = receipt[0] if receipt else await self.deliver(job, deadline)
        except QueueError as error:
            if error.state != "expired":
                await self.broker.post(path + "retry", lease)
            raise
        if outcome == "retry":
            await self.broker.post(path + "retry", lease)
        else:
            # A nonexpiring job can reappear indefinitely after an ambiguous acknowledgement.
            retain = expires // 1000 + 86400 if expires else 2**63 - 1
            with closing(sqlite3.connect(self.pv.operation_db)) as db, db:
                db.execute("INSERT OR IGNORE INTO notification_receipts VALUES (?, ?, ?)",
                           (key, outcome, retain))
            await self.broker.post(path + "ack", lease)
            with closing(sqlite3.connect(self.pv.operation_db)) as db, db:
                db.execute("UPDATE notification_receipts SET expires=? WHERE id=?",
                           (self.clock() // 10**9 + 86400, key))
        emit("player_notification", outcome=outcome)
