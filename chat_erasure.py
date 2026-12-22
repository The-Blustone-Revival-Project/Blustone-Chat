"""Private Platform-V erasure queue and local deletion receipts."""

import asyncio
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import re
import sqlite3
import time

from pv_commands import PVUnavailable
from service_metrics import emit

OPAQUE = re.compile(r"[A-Za-z0-9_-]{43}")
DISCORD_ID = re.compile(r"[1-9][0-9]{0,19}")
UTC_TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?(?:Z|\+00:00)")
TYPE = "discord_user.erasure_requested.v1"
DELIVERY_FIELDS = {"id", "type", "payload", "created_at", "lease_until", "lease_token"}
RECEIPT_RETENTION = 366 * 86400


def epoch_ns(value):
    """Parse the queue's UTC RFC3339 date without rounding its fractional cutoff."""
    if not isinstance(value, str) or not UTC_TIMESTAMP.fullmatch(value):
        raise ValueError("Invalid UTC timestamp")
    head = value[:19]
    seconds = int(datetime.fromisoformat(head).replace(tzinfo=timezone.utc).timestamp())
    digits = value[20:].rstrip("Z").split("+")[0] if value[19] == "." else ""
    return seconds * 10**9 + int(digits.ljust(9, "0"))


def subject_key(subject):
    return sha256(f"blustone-chat-erasure-v1:{subject}".encode()).hexdigest()


def opaque(value):
    return isinstance(value, str) and OPAQUE.fullmatch(value) is not None


@contextmanager
def runtime_lock(state_dir):
    """Keep one Chat runtime authoritative for its files and in-memory state."""
    with closing(sqlite3.connect(state_dir / "chat-runtime.lock", timeout=0)) as db:
        try:
            db.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            raise RuntimeError("Another Chat runtime owns this state directory or the state lock is unavailable.") from None
        yield


@dataclass
class Delivery:
    id: str
    token: str
    subject: str
    cutoff: int
    deadline: int

    @classmethod
    def parse(cls, row):
        if not isinstance(row, dict) or set(row) != DELIVERY_FIELDS or row["type"] != TYPE:
            raise ValueError("Unexpected service message envelope")
        payload = row["payload"]
        if not isinstance(payload, dict) or set(payload) != {"discord_user_id"}:
            raise ValueError("Unexpected erasure subject")
        subject = payload["discord_user_id"]
        if (not isinstance(subject, str) or not DISCORD_ID.fullmatch(subject) or int(subject) >= 2**64
                or not opaque(row["id"]) or not opaque(row["lease_token"])):
            raise ValueError("Invalid service message identifiers")
        cutoff, deadline = epoch_ns(row["created_at"]), epoch_ns(row["lease_until"])
        if cutoff >= deadline:
            raise ValueError("Invalid service message interval")
        return cls(row["id"], row["lease_token"], subject, cutoff, deadline)

    def lease_body(self):
        return {"id": self.id, "lease_token": self.token}


class ErasureJournal:
    def __init__(self, path):
        self.path = path
        with self.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
                id TEXT PRIMARY KEY, subject_key TEXT NOT NULL, cutoff_ns INTEGER NOT NULL,
                state TEXT NOT NULL, updated INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS cutoffs (
                subject_key TEXT PRIMARY KEY, cutoff_ns INTEGER NOT NULL, updated INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS evidence_holds (
                subject_key TEXT PRIMARY KEY)""")

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @contextmanager
    def write(self, dependencies):
        """Serialize attributed writes with establishing a durable cutoff."""
        with self.transaction() as db:
            yield all(not self.suppressed(db, subject, occurred) for subject, occurred in dependencies.items())

    @staticmethod
    def suppressed(db, subject, occurred):
        return db.execute("SELECT 1 FROM cutoffs WHERE subject_key=? AND cutoff_ns>=?",
                          (subject_key(subject), occurred)).fetchone() is not None

    def permitted(self, subject, occurred):
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            return not self.suppressed(db, subject, occurred)

    def begin(self, delivery, lease):
        key, cutoff = subject_key(delivery.subject), delivery.cutoff
        now = int(time.time())
        with self.transaction() as db:
            lease.check()
            db.execute("DELETE FROM deliveries WHERE state='completed' AND updated<?", (now - RECEIPT_RETENTION,))
            db.execute("DELETE FROM cutoffs WHERE updated<? AND subject_key NOT IN "
                       "(SELECT subject_key FROM deliveries WHERE state!='completed')", (now - RECEIPT_RETENTION,))
            old = db.execute("SELECT subject_key, cutoff_ns, state FROM deliveries WHERE id=?",
                             (delivery.id,)).fetchone()
            if old and old[:2] != (key, cutoff):
                return "manual_review_required"
            if old and old[2] == "completed":
                return "completed"
            db.execute("INSERT INTO deliveries VALUES (?, ?, ?, 'pending', ?) "
                       "ON CONFLICT(id) DO UPDATE SET updated=excluded.updated", (delivery.id, key, cutoff, now))
            if db.execute("SELECT 1 FROM evidence_holds WHERE subject_key=?", (key,)).fetchone():
                db.execute("UPDATE deliveries SET state='retained_evidence' WHERE id=?", (delivery.id,))
                return "retained_evidence"
            db.execute("INSERT INTO cutoffs VALUES (?, ?, ?) ON CONFLICT(subject_key) DO UPDATE SET "
                       "cutoff_ns=max(cutoff_ns, excluded.cutoff_ns), updated=excluded.updated", (key, cutoff, now))

    def finish(self, delivery, state, lease):
        with self.transaction() as db:
            lease.check()
            db.execute("UPDATE deliveries SET state=?, updated=? WHERE id=? AND state!='completed'",
                       (state, int(time.time()), delivery.id))


class ActivityGate:
    """Drain active turns and stop admission while the worker cleans local state."""
    def __init__(self):
        self.condition = asyncio.Condition()
        self.active = 0
        self.erasing = False

    @asynccontextmanager
    async def activity(self):
        async with self.condition:
            await self.condition.wait_for(lambda: not self.erasing)
            self.active += 1
        try:
            yield
        finally:
            async with self.condition:
                self.active -= 1
                self.condition.notify_all()

    @asynccontextmanager
    async def exclusive(self):
        async with self.condition:
            await self.condition.wait_for(lambda: not self.erasing)
            self.erasing = True
        try:
            async with self.condition:
                await self.condition.wait_for(lambda: self.active == 0)
            yield
        finally:
            async with self.condition:
                self.erasing = False
                self.condition.notify_all()


class QueueError(RuntimeError):
    def __init__(self, state):
        self.state = state


class Lease:
    def __init__(self, worker, delivery):
        self.worker = worker
        self.delivery = delivery
        self.lost = None
        self.renew_at = self.next_renewal()

    def next_renewal(self):
        now = self.worker.clock()
        return self.delivery.deadline - min(30 * 10**9, (self.delivery.deadline - now) // 2)

    def check(self):
        if self.lost or self.worker.clock() >= self.delivery.deadline:
            raise QueueError(self.lost or "lease_lost")

    async def keep_alive(self):
        while True:
            await asyncio.sleep(max(0, (self.renew_at - self.worker.clock()) / 10**9))
            try:
                self.check()
                body = await self.worker.request("renew", self.delivery.lease_body())
                if set(body) != {"lease_until"}:
                    raise ValueError
                deadline = epoch_ns(body["lease_until"])
                self.check()
                if deadline <= self.worker.clock():
                    raise QueueError("lease_lost")
                self.delivery.deadline = deadline
                self.renew_at = self.next_renewal()
            except (ValueError, QueueError) as error:
                self.lost = error.state if isinstance(error, QueueError) else "protocol_error"
                return


class ErasureWorker:
    def __init__(self, pv, erase, *, clock=time.time_ns, sleep=asyncio.sleep):
        self.pv = pv
        self.erase = erase
        self.clock = clock
        self.sleep = sleep
        self.health = "starting"

    async def request(self, action, body):
        try:
            result = await self.pv.service_message(action, body)
        except (PVUnavailable, OSError, TimeoutError):
            raise QueueError("unavailable") from None
        status = result["status"]
        if status != 200:
            raise QueueError({403: "forbidden", 404: "not_found", 409: "lease_lost",
                              503: "unavailable"}.get(status, "protocol_error"))
        if not isinstance(result["body"], dict):
            raise QueueError("protocol_error")
        return result["body"]

    async def acknowledge(self, body):
        for delay in (0, 1, 2):
            if delay:
                await self.sleep(delay)
            try:
                if await self.request("ack", body) != {"acknowledged": True}:
                    raise QueueError("protocol_error")
                return
            except QueueError as error:
                if error.state != "unavailable" or delay == 2:
                    raise

    async def once(self):
        claim = await self.request("claim", {"limit": 1})
        if set(claim) != {"data"} or not isinstance(claim["data"], list) or len(claim["data"]) > 1:
            raise QueueError("protocol_error")
        if not claim["data"]:
            return
        row = claim["data"][0]
        try:
            delivery = Delivery.parse(row)
            if delivery.cutoff > self.clock():
                raise ValueError("Future erasure cutoff")
        except ValueError:
            if isinstance(row, dict) and opaque(row.get("id")) and opaque(row.get("lease_token")):
                await self.acknowledge({"id": row["id"], "lease_token": row["lease_token"],
                                        "outcome": "blocked", "reason": "unsupported_scope"})
            raise QueueError("protocol_error") from None
        lease = Lease(self, delivery)
        lease.check()
        renewer = asyncio.create_task(lease.keep_alive())
        try:
            try:
                reason = await self.erase(delivery, lease)
                ack = {"outcome": "blocked", "reason": reason} if reason else {"outcome": "completed"}
            except (OSError, sqlite3.Error, TimeoutError):
                ack = {"outcome": "retry", "retry_after_seconds": 30}
            lease.check()
            await self.acknowledge({**delivery.lease_body(), **ack})
            emit("chat_erasure", outcome=ack["outcome"], reason=ack.get("reason", "none"))
        finally:
            renewer.cancel()
            await asyncio.gather(renewer, return_exceptions=True)

    async def run(self, armed=None):
        if armed is not None:
            await armed.wait()
        backoff = 5
        while True:
            try:
                await self.once()
                state, backoff = "connected", 5
            except QueueError as error:
                state = error.state
                backoff = min(60, max(15 if state == "forbidden" else 5, backoff * 2))
            if state != self.health:
                self.health = state
                emit("chat_erasure_queue", status=state)
            await self.sleep(backoff)
