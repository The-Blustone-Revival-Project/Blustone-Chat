import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from chat_erasure import ActivityGate, Delivery, ErasureJournal, Lease, epoch_ns, runtime_lock, subject_key
from erasure_stores import ErasureStores
from player_feedback import PlayerFeedback
from scene_logging import SceneLog
from remembered_facts import RememberedFacts
from pv_commands import PVClient

SUBJECT = "123450987654321012"
OTHER = "987650123456789012"
ID, TOKEN = "a" * 43, "b" * 43
BEFORE = "2026-01-01T00:00:00.100Z"
CUTOFF = "2026-01-01T00:00:00.200000001Z"
AFTER = "2026-01-01T00:00:00.300Z"


def snowflake(date_text):
    return ((epoch_ns(date_text) // 10**6) - 1420070400000) << 22


class RuntimeTests(unittest.TestCase):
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
        self.task = Delivery(ID, TOKEN, SUBJECT, epoch_ns(CUTOFF), time.time_ns()+120*10**9)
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
        held = Delivery("c"*43, TOKEN, OTHER, epoch_ns(CUTOFF), time.time_ns()+120*10**9)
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
