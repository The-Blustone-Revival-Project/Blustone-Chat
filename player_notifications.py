"""Opt-in delivery of Platform-V's existing consent-gated player notices."""

import asyncio
from contextlib import closing
import sqlite3
import time

from chat_erasure import QueueError, epoch_ns
from pv_commands import PVUnavailable
from service_metrics import emit


GAME_NOTICES = {
    "temple_detect": "A temple has been discovered.",
    "hot_deal": "A new hot deal is available.",
    "time_limit_event": "A limited-time event is available.",
    "friend_request": "You have a new friend request.",
    "msg_receive": "You have a new in-game message.",
    "gvg_register": "Guild battle registration is open.",
    "gvg_defense": "The guild battle defense phase has begun.",
    "gvg_offense": "The guild battle offense phase has begun.",
    "gvg_result": "Guild battle results are available.",
}


def notice_text(row):
    kind = row.get("kind")
    if kind == "fulfillment_paused":
        return f"Fight Club reward issuance paused on world {row['server_id']}. Review the fulfillment ledger and delivery receipts before resuming."
    if kind == "pv_support_received":
        return f"New Blustone support request · `{row['reference']}`. Queued for email delivery."
    if kind == "account_deletion_scheduled":
        deadline = epoch_ns(row["delete_at"]) // 10**9
        return (f"Your Blustone account is frozen for deletion. To keep it, use "
                f"the account panel → Cancel deletion before <t:{deadline}:F>. Never share account credentials.")
    if kind == "account_suspended":
        text = "Your Blustone account has been suspended."
        if row.get("resume_at"):
            text += f" The suspension is scheduled to end <t:{epoch_ns(row['resume_at']) // 10**9}:F>."
        return text
    world = row.get("server_name")
    world = " ".join(world[:100].split()) if isinstance(world, str) and world.strip() else "Your world"
    # World names are operator-supplied. Avoid rendering links or markup from them.
    world = world.translate(str.maketrans("", "", "`*_~[]()<>|"))
    if kind in GAME_NOTICES:
        return f"{world} · {GAME_NOTICES[kind]}"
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

    async def authorize(self, body, *, endpoint="/notifications/authorize"):
        from pv_commands import encode
        try:
            result = await self.pv.call("POST", endpoint, body=encode(body))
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
                    # Discord does not distinguish blocking from restrictive DM settings.
                    if getattr(error, "code", None) == 50007:
                        return "dm_unavailable"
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
