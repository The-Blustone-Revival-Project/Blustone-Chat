import asyncio
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from chat_erasure import (
    ActivityGate, Delivery, ErasureJournal, ErasureWorker, Lease, QueueError, TYPE, epoch_ns, runtime_lock, subject_key,
)
from erasure_stores import ErasureStores
from player_feedback import PlayerFeedback
from player_notifications import NotificationWorker
from pv_commands import PVClient, PVUnavailable
from remembered_facts import RememberedFacts
from scene_logging import SceneLog

SUBJECT = "123450987654321012"
OTHER = "987650123456789012"
ID, TOKEN = "a" * 43, "b" * 43
BEFORE = "2026-01-01T00:00:00.100Z"
CUTOFF = "2026-01-01T00:00:00.200000001Z"
AFTER = "2026-01-01T00:00:00.300Z"


def stamp(ns):
    return datetime.fromtimestamp(ns / 10**9, timezone.utc).isoformat()


def snowflake(date_text):
    return ((epoch_ns(date_text) // 10**6) - 1420070400000) << 22


def capture(rows):
    return [{"status": 200, "body": {"data": rows}}]


def delivery(**changes):
    return {"id": ID, "type": TYPE, "payload": {"discord_user_id": SUBJECT},
            "created_at": CUTOFF, "lease_until": stamp(time.time_ns() + 120 * 10**9),
            "lease_token": TOKEN, **changes}


class QueueStub:
    def __init__(self, action_responses):
        self.responses = action_responses
        self.calls = []

    async def service_message(self, action, body):
        self.calls.append((action, body))
        response = self.responses[action].pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class QueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_invalid_scope_and_pvid_only_are_never_processed(self):
        for row in (None, delivery(type="player.erasure_requested.v1"),
                    delivery(payload={"pvid": "123"}), delivery(payload={"discord_user_id": SUBJECT, "pvid": "123"}),
                    delivery(payload={"discord_user_id": "0" + SUBJECT}), delivery(extra=True)):
            pv = QueueStub({"claim": capture([row] if row else []),
                            "ack": [{"status": 200, "body": {"acknowledged": True}}]})
            erase = AsyncMock()
            worker = ErasureWorker(pv, erase)
            if row:
                with self.assertRaisesRegex(QueueError, "protocol_error"):
                    await worker.once()
                self.assertEqual(pv.calls[-1][1]["reason"], "unsupported_scope")
            else:
                await worker.once()
            erase.assert_not_called()
            self.assertEqual(pv.calls[0], ("claim", {"limit": 1}))

    async def test_lost_ack_is_retried_without_repeating_cleanup(self):
        pv = QueueStub({"claim": capture([delivery()]), "ack": [
            PVUnavailable(), {"status": 503, "body": {}}, {"status": 200, "body": {"acknowledged": True}}]})
        erase = AsyncMock(return_value=None)
        await ErasureWorker(pv, erase, sleep=AsyncMock()).once()
        erase.assert_awaited_once()
        self.assertEqual(pv.calls[1:], [("ack", {"id": ID, "lease_token": TOKEN, "outcome": "completed"})] * 3)

    async def test_renews_during_long_cleanup_and_stops_on_lost_lease(self):
        for status in (200, 403, 409):
            renewed = asyncio.Event()
            calls = []

            async def request(action, body):
                calls.append((action, body))
                if action == "claim":
                    return capture([delivery(lease_until=stamp(time.time_ns() + 300_000_000))])[0]
                if action == "renew":
                    renewed.set()
                    return {"status": status, "body": {"lease_until": stamp(time.time_ns() + 20 * 10**9)}}
                return {"status": 200, "body": {"acknowledged": True}}

            async def erase(_, lease):
                await asyncio.wait_for(renewed.wait(), 2)
                lease.check()

            worker = ErasureWorker(SimpleNamespace(service_message=request), erase)
            if status == 200:
                await worker.once()
                self.assertEqual(calls[-1][0], "ack")
            else:
                with self.assertRaises(QueueError):
                    await worker.once()
                self.assertEqual(calls[-1][0], "renew")
            self.assertEqual(calls[1], ("renew", {"id": ID, "lease_token": TOKEN}))

    async def test_unavailable_revoked_and_not_found_are_not_completion(self):
        for status, state in ((403, "forbidden"), (404, "not_found"), (503, "unavailable")):
            worker = ErasureWorker(QueueStub({"claim": [{"status": status, "body": {}}]}), AsyncMock())
            with self.assertRaisesRegex(QueueError, state):
                await worker.once()
        self.assertEqual(epoch_ns(CUTOFF) - epoch_ns("2026-01-01T00:00:00.2Z"), 1)

    async def test_bridge_uses_private_prefix_without_player_actor_and_rejects_duplicate_keys(self):
        with TemporaryDirectory() as directory:
            pv = PVClient("bridge", "https://private", "ca", "cert", "key", Path(directory) / "state.db")
            with patch("pv_commands.subprocess.run") as bridge:
                bridge.return_value = SimpleNamespace(stdout=b'{"status":200,"body":{"data":[]}}')
                await pv.service_message("claim", {"limit": 1})
                self.assertIn("/internal/services/v1/messages/claim", bridge.call_args.args[0])
                self.assertNotIn("-actor", bridge.call_args.args[0])
                self.assertEqual(json.loads(bridge.call_args.kwargs["input"]), {"limit": 1})
                bridge.return_value.stdout = b'{"status":200,"body":{"data":[],"data":[]}}'
                with self.assertRaises(PVUnavailable):
                    await pv.service_message("claim", {"limit": 1})

    def test_second_runtime_cannot_take_over_live_state(self):
        with TemporaryDirectory() as directory, runtime_lock(Path(directory)):
            with self.assertRaisesRegex(RuntimeError, "state directory"):
                with runtime_lock(Path(directory)):
                    self.fail("Overlapping runtime lock")

class StoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.journal = ErasureJournal(self.root / "erasure.db")
        self.pv = PVClient("bridge", "https://private", "ca", "cert", "key", self.root / "operations.db")
        self.feedback = PlayerFeedback(self.root / "feedback.db")
        self.facts = RememberedFacts(self.root / "facts.db")
        self.gate = ActivityGate()
        self.deleted = AsyncMock()
        self.scrubbed = []
        self.stores = ErasureStores(self.journal, self.gate, self.root / "logs", self.feedback, self.facts,
                                    self.pv, lambda *args: self.scrubbed.append(args), self.deleted, lambda _: False)
        self.log = SceneLog(self.root / "logs", "production", "discord", journal=self.journal)
        self.task = Delivery.parse(delivery())
        self.lease = Lease(SimpleNamespace(clock=time.time_ns), self.task)

    def prompts(self):
        return (self.log.folder / "user-prompts.jsonl").read_text(encoding="utf-8")

    def feedback_for(self, subject, date_text):
        self.feedback.save([(date_text, "Player", "complaint", "neutral", "fixture", subject)])

    async def test_partial_erase_restart_and_duplicates_preserve_mixed_and_newer_data(self):
        old, new = snowflake(BEFORE), snowflake(AFTER)
        self.log.prompt(old, "A", "C001", "old subject text", discord_user_id=SUBJECT)
        self.log.prompt(old + 1, "B", "C001", "other player text", discord_user_id=OTHER)
        self.log.dependencies = {SUBJECT: epoch_ns(BEFORE), OTHER: epoch_ns(BEFORE)}
        self.log.model_request(old + 1, "C001", {"text": "derived context"})
        self.log.reply(old + 1, "C001", "Lantern", "derived reply")
        self.log.prompt(new, "A", "C001", "new subject text", discord_user_id=SUBJECT)
        self.log.dependencies = {SUBJECT: epoch_ns(AFTER)}
        self.log.reply(new, "C001", "Lantern", "new reply")
        self.feedback_for(SUBJECT, BEFORE)
        with closing(sqlite3.connect(self.feedback.path)) as db, db:
            db.execute("UPDATE feedback SET state='closed'")
        self.feedback_for(SUBJECT, AFTER)
        self.feedback_for(OTHER, BEFORE)
        self.pv.prepare(f"discord_{old}", SUBJECT, "PUT", "/players/me/nickname", b"fixture", None)
        self.pv.prepare(f"discord_{new}", SUBJECT, "PUT", "/players/me/nickname", b"new", None)
        self.pv.schedule_export_message(10, 20, 30, actor=SUBJECT, requested_ns=epoch_ns(BEFORE))

        with patch("erasure_stores.erase_operations", side_effect=sqlite3.OperationalError):
            with self.assertRaises(sqlite3.OperationalError):
                await self.stores(self.task, self.lease)
        self.assertNotIn("old subject text", self.prompts())
        with closing(sqlite3.connect(self.journal.path)) as db:
            self.assertEqual(db.execute("SELECT state FROM deliveries").fetchone(), ("pending",))
        self.stores.journal = ErasureJournal(self.journal.path)
        self.assertIsNone(await self.stores(self.task, self.lease))
        self.assertIsNone(await self.stores(self.task, self.lease))
        self.assertNotIn("derived", (self.log.folder / "agent-replies.jsonl").read_text())
        self.assertIn("new reply", (self.log.folder / "agent-replies.jsonl").read_text())
        self.assertIn("other player text", self.prompts())
        self.assertIn("new subject text", self.prompts())
        self.deleted.assert_awaited_once_with("10", "20")
        with closing(sqlite3.connect(self.feedback.path)) as db:
            self.assertEqual(db.execute("SELECT discord_user_id, recorded_at FROM feedback ORDER BY rowid").fetchall(),
                             [(SUBJECT, AFTER), (OTHER, BEFORE)])
        with closing(sqlite3.connect(self.pv.operation_db)) as db:
            self.assertEqual(db.execute("SELECT body FROM operations").fetchall(), [(b"new",)])

    async def test_legacy_attribution_and_retained_evidence_are_blocked(self):
        self.feedback_for(None, BEFORE)
        old = snowflake(BEFORE)
        self.log.prompt(old, "Possibly anyone", "C001", "legacy prompt")
        self.assertEqual(await self.stores(self.task, self.lease), "manual_review_required")
        self.assertIn("legacy prompt", self.prompts())
        held = Delivery.parse(delivery(id="c" * 43, payload={"discord_user_id": OTHER}))
        self.feedback_for(OTHER, BEFORE)
        with self.journal.transaction() as db:
            db.execute("INSERT INTO evidence_holds VALUES (?)", (subject_key(OTHER),))
        self.assertEqual(await self.stores(held, Lease(SimpleNamespace(clock=time.time_ns), held)), "retained_evidence")
        with closing(sqlite3.connect(self.feedback.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM feedback WHERE discord_user_id=?", (OTHER,)).fetchone(), (1,))

    async def test_waits_for_active_callbacks_and_blocks_late_log_writes(self):
        old = snowflake(BEFORE)
        async with self.gate.activity():
            worker = asyncio.create_task(self.stores(self.task, self.lease))
            await asyncio.sleep(0)
            self.assertFalse(worker.done())
            self.log.prompt(old, "A", "C001", "in flight", discord_user_id=SUBJECT)
        await worker
        self.log.dependencies = {SUBJECT: epoch_ns(BEFORE)}
        self.log.model_request(old, "C001", {"text": "late retry"})
        self.log.prompt(old, "A", "C001", "late callback", discord_user_id=SUBJECT)
        self.assertEqual(self.prompts(), "")
        self.assertFalse((self.log.folder / "model-requests.jsonl").exists())

    async def test_newer_legacy_copy_blocks_review_without_deleting_newer_activity(self):
        old, new = snowflake(BEFORE), snowflake(AFTER)
        self.log.prompt(old, "A", "C001", "source for review", discord_user_id=SUBJECT)
        self.log.prompt(new, "B", "C001", "new other player", discord_user_id=OTHER)
        self.log.reply(new, "C001", "Lantern", "possible copy of earlier context")
        for _ in range(2):
            self.assertEqual(await self.stores(self.task, self.lease), "manual_review_required")
        self.assertIn("source for review", self.prompts())
        self.assertIn("new other player", self.prompts())
        self.assertIn("possible copy", (self.log.folder / "agent-replies.jsonl").read_text())


class NoticeTests(unittest.IsolatedAsyncioTestCase):
    async def test_dm_only_expiry_and_terminal_receipt_prevent_resend(self):
        with TemporaryDirectory() as temp:
            dm = SimpleNamespace(send=AsyncMock())
            user = SimpleNamespace(create_dm=AsyncMock(return_value=dm))
            client = SimpleNamespace(get_user=lambda _: user)
            discord = SimpleNamespace(AllowedMentions=SimpleNamespace(none=lambda: None),
                                      HTTPException=type("HTTPException", (Exception,), {}))
            now = time.time_ns()
            row = {"id": ID, "lease_token": TOKEN, "delivery": "dm", "recipient_discord_id": SUBJECT,
                   "kind": "account_suspended", "created_at": stamp(now - 10**9),
                   "expires_at": stamp(now + 300 * 10**9), "lease_until": stamp(now + 20 * 10**9)}
            reply = {"status": 200, "body": {"acknowledged": True}}
            claim = capture([row])[0]
            pv = SimpleNamespace(operation_db=Path(temp) / "pv.db",
                                 call=AsyncMock(side_effect=[claim, reply, claim, reply]))
            worker = NotificationWorker(pv, discord, client)
            await worker.once()
            await worker.once()
            dm.send.assert_awaited_once()
            self.assertEqual(pv.call.call_args_list[-1].args, ("POST", "/notifications/ack"))
            expired = {**row, "id": "c" * 43, "expires_at": stamp(now - 1_000_000)}
            pv.call.side_effect = capture([expired])
            with self.assertRaisesRegex(QueueError, "expired"):
                await worker.once()
            dm.send.assert_awaited_once()

            erased = {**row, "id": "d" * 43}
            worker.journal = SimpleNamespace(permitted=lambda *_: False)
            pv.call.side_effect = [capture([erased])[0], reply]
            await worker.once()
            dm.send.assert_awaited_once()
            self.assertEqual(json.loads(pv.call.call_args.kwargs["body"])["outcome"], "undeliverable")
