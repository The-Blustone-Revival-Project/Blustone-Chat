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
from player_notifications import GAME_NOTICES, NotificationWorker
from chat_erasure import opaque, ErasureWorker, TYPE, Delivery, Lease
from service_metrics import emit
from world_names import WorldNames

TOKEN = re.compile(r"[a-zA-Z0-9_-]{1,128}")
KINDS = set(GAME_NOTICES) | {"fulfillment_paused", "pv_support_received", "account_deletion_scheduled", "account_suspended", "maintenance_entry_denied", "maintenance_reminder"}


class NotificationQueue:
    """Use the Chat consumer identity only on the configured queue origin."""

    def __init__(self, queue="notification"):
        if queue not in ("notification", "broadcast", "account-delete-chat", "export-chat"):
            raise ValueError("Unsupported queue")
        origin = os.environ.get("NATARA_QUEUE_ORIGIN", "")
        url = urlsplit(origin)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.path not in ("", "/") or url.query or url.fragment
                or "\\" in origin or url.port == 0):
            raise ValueError("NATARA_QUEUE_ORIGIN must be a private HTTPS origin")
        self.base = origin.rstrip("/") + f"/v1/{queue}/"
        self.tls = ssl.create_default_context(cafile=os.environ["NATARA_QUEUE_CA"])
        self.tls.minimum_version = ssl.TLSVersion.TLSv1_3
        self.tls.load_cert_chain(os.environ["NATARA_QUEUE_CERT"], os.environ["NATARA_QUEUE_KEY"])

    async def post(self, path, body, *, key=None, session=None):
        try:
            headers = {"Idempotency-Key": key} if key else {}
            async with (session or self.session).post(self.base + path, json=body, ssl=self.tls, headers=headers,
                                         allow_redirects=False) as response:
                if response.status == 204:
                    return None
                if response.status == 200 and path in ("claim", "submit"):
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
    if not isinstance(kind, str) or kind not in KINDS:
        raise ValueError
    if not opaque(payload.get("notice_id")):
        raise ValueError
    fields = {"notice_id", "type", "recipient_discord_id", "kind"}
    row = {"kind": kind}
    end = None
    if kind == "pv_support_received":
        fields.add("reference")
        reference = payload.get("reference")
        if not isinstance(reference, str) or not re.fullmatch("[A-F0-9]{16}", reference):
            raise ValueError
        row["reference"] = reference
    elif kind == "account_deletion_scheduled":
        fields.add("resume_at")
        end = epoch_ns(payload.get("resume_at"))
        row["delete_at"] = payload["resume_at"]
    elif kind == "account_suspended":
        if "resume_at" in payload:
            fields.add("resume_at")
            end = epoch_ns(payload["resume_at"])
            row["resume_at"] = payload["resume_at"]
    else:
        fields.add("server_id")
        world = payload.get("server_id")
        if not isinstance(world, str) or not re.fullmatch("[1-9][0-9]{0,9}", world) or int(world) >= 2**31:
            raise ValueError
        row["server_id"] = int(world)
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
        self.worlds = WorldNames(self.pv)

    async def run(self, armed):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25),
                                         cookie_jar=aiohttp.DummyCookieJar()) as session:
            self.broker.session = session
            await super().run(armed)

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
            # Operational alarms have no player notice in PV. Only the operator
            # explicitly configured on this bot can receive this fixed template.
            if row["kind"] == "fulfillment_paused":
                if (subject != os.getenv("FC_ALERT_OPERATOR") or
                        str(row["server_id"]) != os.getenv("FC_ALERT_WORLD")):
                    return "retry"
                created = job.get("scheduled_ms")
                if type(created) is not int or created <= 0:
                    return "retry"
                result = await self.send(row, subject, deadline, created * 1_000_000)
                return "delivered" if result == "delivered" else "retry"
            # A broker lease grants delivery responsibility, never consent.
            decision = await self.authorize( {"id": job["payload"]["notice_id"]})
            if decision == {"allowed": False}:
                return "undeliverable"
            if decision.get("allowed") is not True or decision.get("payload") != job["payload"]:
                raise QueueError("protocol_error")
            try:
                created = epoch_ns(decision["created_at"])
                deadline = min(deadline, epoch_ns(decision["expires_at"]))
            except (KeyError, ValueError, OverflowError, OSError):
                raise QueueError("protocol_error") from None
            if "server_id" in row:
                world = row["server_id"]
                row["server_name"] = await self.worlds.lookup(world) or f"World #{world}"
            return await self.send(row, subject, deadline, created)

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
            # Save the failed delivery first. On redelivery retry only the PV
            # callback, never another DM to a recipient who cannot receive it.
            if outcome == "dm_unavailable":
                try:
                    reply = await self.authorize({"id": job["payload"]["notice_id"]},
                                                 endpoint="/notifications/dm-unavailable")
                    if type(reply.get("applied")) is not bool:
                        raise QueueError("protocol_error")
                except QueueError:
                    await self.broker.post(path + "retry", lease)
                    raise
                outcome = "undeliverable"
            await self.broker.post(path + "ack", lease)
            with closing(sqlite3.connect(self.pv.operation_db)) as db, db:
                db.execute("UPDATE notification_receipts SET expires=? WHERE id=?",
                           (self.clock() // 10**9 + 86400, key))
        emit("player_notification", outcome=outcome)


class BrokerErasureWorker(ErasureWorker):
    """Adapt broker leases to the existing single-flight erasure journal."""

    def __init__(self, *args, broker=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.broker = broker or NotificationQueue("account-delete-chat")

    async def run(self, armed=None):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25),
                                         cookie_jar=aiohttp.DummyCookieJar()) as session:
            self.broker.session = session
            await super().run(armed)

    async def renew(self, delivery):
        # Renewal gives 900 seconds. Discount round-trip time and a safety margin.
        start = self.clock()
        await self.broker.post(self.path + "renew", {"lease": delivery.token})
        return start + 890 * 10**9

    async def once(self):
        job = await self.broker.post("claim", {"lease_seconds": 300})
        if job is None:
            return
        try:
            payload = job["payload"]
            if (not TOKEN.fullmatch(job["id"]) or not TOKEN.fullmatch(job["lease"])
                    or not isinstance(payload, dict) or payload["type"] != TYPE
                    or set(payload) != {"event_id", "created_at", "type", "discord_user_id"}
                    or not opaque(payload["event_id"]) or not DISCORD_ID.fullmatch(payload["discord_user_id"])
                    or int(payload["discord_user_id"]) >= 2**64 or type(job["until_ms"]) is not int):
                raise ValueError
            # PV's original event time protects activity after a new account link.
            delivery = Delivery(payload["event_id"], job["lease"], payload["discord_user_id"],
                                epoch_ns(payload["created_at"]), job["until_ms"] * 10**6)
            if delivery.cutoff > self.clock():
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            raise QueueError("protocol_error") from None
        self.path = f"jobs/{job['id']}/"
        lease = Lease(self, delivery)
        lease.check()
        renewer = asyncio.create_task(lease.keep_alive())
        try:
            try:
                reason = await self.erase(delivery, lease)
            except (OSError, sqlite3.Error, TimeoutError):
                reason = "storage_unavailable"
        finally:
            renewer.cancel()
            await asyncio.gather(renewer, return_exceptions=True)
        lease.check()
        # A lost acknowledgement is safe. The journal recognizes the event ID.
        action = "retry" if reason else "ack"
        await self.broker.post(self.path + action, {"lease": delivery.token})
        emit("chat_erasure", outcome=action, reason=reason or "none")
