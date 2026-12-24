"""Opt-in delivery of Platform-V's existing consent-gated player notices."""

import asyncio
from contextlib import closing, nullcontext
import sqlite3
import time

from chat_erasure import DISCORD_ID, epoch_ns, opaque, QueueError
from pv_commands import PVUnavailable
from service_metrics import emit


def notice_text(row):
    kind = row.get("kind")
    if kind == "account_suspended":
        text = "Your Blustone account has been suspended."
        if row.get("resume_at"):
            text += f" The suspension is scheduled to end <t:{epoch_ns(row['resume_at']) // 10**9}:F>."
        return text
    world = row.get("server_name")
    world = " ".join(world[:100].split()) if isinstance(world, str) and world.strip() else "Your world"
    # World names are operator-supplied. Avoid rendering links or markup from them.
    world = world.translate(str.maketrans("", "", "`*_~[]()<>|"))
    if kind == "maintenance_entry_denied":
        return f"{world} is under maintenance. Restart the game to refresh the world list."
    if kind == "maintenance_reminder":
        when = epoch_ns(row["maintenance_starts_at"]) // 10**9
        return f"{world} has scheduled maintenance starting <t:{when}:F>."
    raise ValueError("Unknown player notification kind")


class NotificationWorker:
    success_delay = 5

    def __init__(self, pv, discord, client, *, journal=None, gate=None, clock=time.time_ns):
        self.pv, self.discord, self.client = pv, discord, client
        self.journal, self.gate, self.clock = journal, gate, clock
        self.health = "starting"
        self.dm_failures = 0
        with closing(sqlite3.connect(pv.operation_db)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS notification_receipts "
                       "(id TEXT PRIMARY KEY, outcome TEXT NOT NULL, expires INTEGER NOT NULL)")

    async def request(self, action, body):
        from pv_commands import encode
        try:
            result = await self.pv.call("POST", "/notifications/" + action, body=encode(body))
        except (PVUnavailable, OSError, TimeoutError):
            raise QueueError("unavailable") from None
        if result["status"] != 200:
            raise QueueError({401: "invalid_credentials", 403: "forbidden", 404: "not_found",
                              409: "lease_lost", 410: "expired", 503: "unavailable"}.get(
                                  result["status"], "protocol_error"))
        if not isinstance(result["body"], dict):
            raise QueueError("protocol_error")
        return result["body"]

    async def send(self, row, subject, deadline, created):
        def remaining():
            if self.journal is not None and not self.journal.permitted(subject, created):
                raise QueueError("erased")
            seconds = (deadline - self.clock()) / 10**9
            if seconds <= 0:
                raise QueueError("expired")
            return seconds

        try:
            text = notice_text(row)
            # Claim one at a time. discord.py handles Discord buckets and Retry-After.
            timeout = remaining()
            user = self.client.get_user(int(subject))
            if user is None:
                user = await asyncio.wait_for(self.client.fetch_user(int(subject)), timeout)
            timeout = remaining()
            channel = await asyncio.wait_for(user.create_dm(), timeout)
            timeout = remaining()
            await asyncio.wait_for(channel.send(text, allowed_mentions=self.discord.AllowedMentions.none(),
                                                suppress_embeds=True),
                                   timeout)
            self.dm_failures = 0
            return "delivered"
        except self.discord.HTTPException as error:
            if error.status == 401:
                raise QueueError("invalid_credentials") from None
            if error.status in (403, 404):
                if error.status == 403:
                    self.dm_failures += 1
                return "undeliverable"
            return "retry"
        except (KeyError, ValueError):
            return "undeliverable"
        except QueueError as error:
            if error.state == "erased":
                return "undeliverable"
            raise
        except (OSError, TimeoutError):
            return "retry"

    async def once(self):
        claim = await self.request("claim", {"limit": 1})
        if set(claim) != {"data"} or not isinstance(claim["data"], list) or len(claim["data"]) > 1:
            raise QueueError("protocol_error")
        if not claim["data"]:
            return
        row = claim["data"][0]
        if not isinstance(row, dict) or not opaque(row.get("id")) or not opaque(row.get("lease_token")):
            raise QueueError("protocol_error")
        subject = row.get("recipient_discord_id")
        if (row.get("delivery") != "dm" or not isinstance(subject, str) or not DISCORD_ID.fullmatch(subject)
                or int(subject) >= 2**64):
            raise QueueError("protocol_error")
        try:
            created = epoch_ns(row["created_at"])
            expires = epoch_ns(row["expires_at"])
            deadline = min(expires, epoch_ns(row["lease_until"]))
        except (ValueError, KeyError):
            raise QueueError("protocol_error") from None
        with closing(sqlite3.connect(self.pv.operation_db)) as db, db:
            receipt = db.execute("SELECT outcome FROM notification_receipts WHERE id=?", (row["id"],)).fetchone()
        if receipt:
            outcome = receipt[0]
        else:
            async with self.gate.activity() if self.gate is not None else nullcontext():
                outcome = await self.send(row, subject, deadline, created)
            if outcome != "retry":
                with closing(sqlite3.connect(self.pv.operation_db)) as db, db:
                    db.execute("INSERT OR IGNORE INTO notification_receipts VALUES (?, ?, ?)",
                               (row["id"], outcome, expires // 10**9 + 86400))
        ack = {"id": row["id"], "lease_token": row["lease_token"], "outcome": outcome}
        for delay in (0, 1, 2):
            if delay:
                await asyncio.sleep(delay)
            try:
                if await self.request("ack", ack) != {"acknowledged": True}:
                    raise QueueError("protocol_error")
                break
            except QueueError as error:
                if error.state != "unavailable" or delay == 2:
                    raise
        emit("player_notification", outcome=outcome)

    async def run(self, armed):
        await armed.wait()
        backoff = 5
        while True:
            try:
                with closing(sqlite3.connect(self.pv.operation_db)) as db, db:
                    db.execute("DELETE FROM notification_receipts WHERE expires<?", (self.clock() // 10**9,))
                await self.once()
                self.health, backoff = "connected", self.success_delay
            except QueueError as error:
                self.health = error.state
                if error.state == "invalid_credentials":
                    emit("player_notification_queue", status=self.health)
                    return
                backoff = min(60, backoff * 2)
            except sqlite3.Error:
                self.health, backoff = "unavailable", min(60, backoff * 2)
            if self.dm_failures >= 3:
                self.health, backoff = "dm_restricted", 300
                self.dm_failures = 0
            await asyncio.sleep(backoff)
