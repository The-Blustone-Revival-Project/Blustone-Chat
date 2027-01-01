import asyncio
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from chat_erasure import QueueError
from queue_notifications import BrokerNotificationWorker, NotificationQueue


class FakeHTTPError(Exception):
    def __init__(self, status):
        self.status = status


class Notifications(unittest.IsolatedAsyncioTestCase):
    def test_support_notice_only_allows_reference(self):
        from queue_notifications import template
        from player_notifications import notice_text
        payload = {**self.payload, "kind": "pv_support_received", "reference": "1234567890ABCDEF"}
        _, row, _ = template(payload)
        self.assertIn(payload["reference"], notice_text(row))
        for extra in ({"reference": "@everyone"}, {"message": "private"}, {"reply_to": "test@example.org"}):
            with self.assertRaises(ValueError):
                template({**payload, **extra})

    def test_fulfillment_pause(self):
        from queue_notifications import template
        from player_notifications import notice_text
        payload = {**self.payload, "kind": "fulfillment_paused", "server_id": "4"}
        _, row, _ = template(payload)
        self.assertIn("paused on world 4", notice_text(row))
        with self.assertRaises(ValueError):
            template({**payload, "message": "@everyone"})

    async def test_operator_alarm_is_pinned(self):
        self.job["payload"] = {**self.payload, "kind": "fulfillment_paused", "server_id": "4"}
        self.job["scheduled_ms"] = self.now // 10**6
        with patch.dict(os.environ, FC_ALERT_WORLD="4", FC_ALERT_OPERATOR="124"):
            await self.worker.once()
            self.settled("retry")
            self.channel.send.assert_not_awaited()
        self.post.side_effect = [self.job, None]
        with patch.dict(os.environ, FC_ALERT_WORLD="4", FC_ALERT_OPERATOR="123"):
            await self.worker.once()
            self.settled("ack")
            self.channel.send.assert_awaited_once()
        self.pv.call.assert_not_awaited()

    def test_deletion_notice(self):
        from queue_notifications import template
        from player_notifications import notice_text
        payload = {**self.payload, "kind": "account_deletion_scheduled", "resume_at": "2030-01-01T00:00:00Z"}
        _, row, end = template(payload)
        self.assertIn("Cancel deletion", notice_text(row))
        self.assertGreater(end, 0)
        del payload["resume_at"]
        with self.assertRaises(ValueError):
            template(payload)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.pv = SimpleNamespace(operation_db=Path(directory.name)/"operations.db", call=AsyncMock())
        self.client = Mock()
        self.channel = SimpleNamespace(send=AsyncMock())
        self.client.get_user.return_value.create_dm = AsyncMock(return_value=self.channel)
        self.discord = SimpleNamespace(HTTPException=FakeHTTPError, AllowedMentions=Mock())
        self.payload = {"type": "notification.dm.v1", "kind": "account_suspended",
                        "recipient_discord_id": "123"}
        self.payload["notice_id"] = "a"*43
        self.decision = {"allowed": True, "payload": self.payload, "created_at": "2026-01-01T00:00:00Z",
                         "expires_at": "2099-01-01T00:00:00Z"}
        self.pv.call.return_value = {"status": 200, "body": self.decision}
        self.now = time.time_ns()
        self.job = {"id": "abc", "lease": "abc123", "until_ms": self.now//10**6+120000,
                    "payload": self.payload}
        self.post = AsyncMock(side_effect=[self.job, None])
        self.worker = BrokerNotificationWorker(self.pv, self.discord, self.client,
                                               broker=SimpleNamespace(post=self.post), clock=lambda: self.now)

    def settled(self, action):
        self.post.assert_awaited_with("jobs/abc/"+action, {"lease": "abc123"})

    async def test_lost_ack_then_restart_without_ttl(self):
        self.post.side_effect = [self.job, QueueError("unavailable"), dict(self.job, lease="next"), None]
        with self.assertRaises(QueueError):
            await self.worker.once()
        self.assertEqual(self.pv.call.await_args.args, ("POST", "/notifications/authorize"))
        await BrokerNotificationWorker(self.pv, self.discord, self.client, broker=self.worker.broker).once()
        self.post.assert_awaited_with("jobs/abc/ack", {"lease": "next"})
        self.channel.send.assert_awaited_once()

    async def test_unavailable_dm_retries_only_report(self):
        error = FakeHTTPError(403)
        error.code = 50007
        self.channel.send.side_effect = error
        self.pv.call.side_effect = [self.pv.call.return_value, {"status": 503, "body": {}},
                                    {"status": 200, "body": {"applied": True}}]
        self.post.side_effect = [self.job, None, self.job, None]
        with self.assertRaises(QueueError):
            await self.worker.once()
        self.settled("retry")
        await self.worker.once()
        self.settled("ack")
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.pv.call.await_args.args, ("POST", "/notifications/dm-unavailable"))
        import json
        self.assertEqual(json.loads(self.pv.call.await_args.kwargs["body"]), {"id": self.payload["notice_id"]})

    async def test_unrelated_forbidden_does_not_mute(self):
        self.channel.send.side_effect = FakeHTTPError(403)
        await self.worker.once()
        self.settled("ack")
        self.assertEqual(self.pv.call.await_count, 1)

    async def test_consent(self):
        self.pv.call.return_value["body"] = {"allowed": False}
        await self.worker.once()
        self.client.get_user.assert_not_called()
        self.settled("ack")

    async def test_wrong_subject(self):
        self.decision["payload"] = dict(self.payload, recipient_discord_id="987")
        with self.assertRaises(QueueError):
            await self.worker.once()
        self.client.get_user.assert_not_called()
        self.settled("retry")

    async def test_pv_failure(self):
        self.pv.call.return_value = {"status": 503, "body": {}}
        with self.assertRaises(QueueError):
            await self.worker.once()
        self.channel.send.assert_not_awaited()
        self.settled("retry")

    async def test_unsupported_payload(self):
        self.payload["text"] = "@everyone"
        await self.worker.once()
        self.pv.call.assert_not_awaited()
        self.settled("retry")

    async def test_expiry_during_dm_creation(self):
        self.job["expires_ms"] = self.now//10**6 + 5000
        async def slow():
            self.now += 6*10**9
            return self.channel
        self.client.get_user.return_value.create_dm.side_effect = slow
        with self.assertRaises(QueueError):
            await self.worker.once()
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.post.await_count, 1)

    async def test_prior_erasure(self):
        self.worker.journal = Mock()
        self.worker.journal.permitted.return_value = False
        await self.worker.once()
        self.channel.send.assert_not_awaited()
        self.settled("ack")

    async def test_game_templates(self):
        from player_notifications import GAME_NOTICES
        self.assertEqual(len(GAME_NOTICES), 9)
        for kind, message in GAME_NOTICES.items():
            self.payload.update(kind=kind, server_id="4")
            self.job["id"] = kind
            self.post.side_effect = [self.job, None]
            await self.worker.once()
            self.assertIn(message, self.channel.send.await_args.args[0])
        self.assertEqual(self.channel.send.await_count, 9)

    async def test_other_world(self):
        self.pv.call.return_value["body"] = {"allowed": False}
        self.payload.update(kind="maintenance_reminder", server_id="5",
                            maintenance_starts_at="2099-01-01T00:00:00Z")
        await self.worker.once()
        self.channel.send.assert_not_awaited()
        self.settled("ack")

    async def test_world_dm_with_catalog(self):
        self.payload.update(kind="maintenance_entry_denied",server_id="4")
        self.pv.call.side_effect=[self.pv.call.return_value,{"status":200,"body":{"data":{
            "app_srv_name_list":[{"srv_id":4,"name":"Snowfield Test"}]}}}]
        await self.worker.once()
        self.assertIn("Snowfield Test is under maintenance", self.channel.send.await_args.args[0])
        self.pv.call.assert_awaited_with("GET","/catalog?language=en")
        self.settled("ack")

    async def test_world_dm(self):
        self.payload.update(kind="maintenance_entry_denied", server_id="4")
        await self.worker.once()
        self.assertIn("World #4", self.channel.send.await_args.args[0])
        self.assertTrue(self.channel.send.await_args.kwargs["suppress_embeds"])
        self.discord.AllowedMentions.none.assert_called_once()
        self.settled("ack")

    async def test_blocked(self):
        self.channel.send.side_effect = FakeHTTPError(403)
        await self.worker.once()
        self.settled("ack")

    async def test_transient(self):
        self.channel.send.side_effect = FakeHTTPError(503)
        await self.worker.once()
        self.settled("retry")

    def test_invalid_origin(self):
        for origin in ("http://queue", "https://user@queue", "https://queue/path"):
            with patch.dict(os.environ, NATARA_QUEUE_ORIGIN=origin), self.assertRaises(ValueError):
                NotificationQueue()

    @unittest.skipUnless(os.getenv("CHAT_TEST_QUEUE_DIR"), "requires disposable loopback workflow Queue")
    async def test_local_workflow(self):
        import secrets
        import runpy
        root = Path(os.environ["CHAT_TEST_QUEUE_DIR"]).resolve()
        call = runpy.run_path(str(root.parents[1]/"tools/testclient.py"))["call"]
        env = {"NATARA_QUEUE_ORIGIN": "https://127.0.0.1:19443",
               "NATARA_QUEUE_CA": str(root/"chat/ca.crt"),
               "NATARA_QUEUE_CERT": str(root/"chat/client.crt"),
               "NATARA_QUEUE_KEY": str(root/"chat/client.key")}
        with patch.dict(os.environ, env):
            worker = BrokerNotificationWorker(self.pv, self.discord, self.client)
        job = await asyncio.to_thread(call, "pv", "/v1/notification/submit",
                                      {"payload": self.payload, "ttl_seconds": 60},
                                      key=secrets.token_hex(16), directory=str(root))
        armed = asyncio.Event()
        armed.set()
        task = asyncio.create_task(worker.run(armed))
        try:
            for _ in range(40):
                await asyncio.sleep(.15)
                receipt = await asyncio.to_thread(call, "pv", "/v1/notification/receipts/"+job["id"],
                                                  directory=str(root))
                if receipt["state"] == "done":
                    break
            self.assertEqual(receipt["state"], "done", worker.health)
            self.channel.send.assert_awaited_once()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
