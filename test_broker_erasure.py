import os
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp
from chat_erasure import QueueError
from queue_notifications import BrokerErasureWorker, NotificationQueue, TYPE


class ErasureDelivery(unittest.IsolatedAsyncioTestCase):
    async def test_cutoff_and_outcomes(self):
        queue = AsyncMock()
        job = {"id": "job", "lease": "token", "until_ms": time.time_ns() // 1000000 + 300000,
               "payload": {"event_id": "a"*43, "created_at": "2026-01-01T00:00:00.123456789Z",
                           "type": TYPE, "discord_user_id": "2001"}}
        for reason, action in [(None, "ack"), ("retained_evidence", "retry")]:
            queue.post.side_effect = [job, None]
            erase = AsyncMock(return_value=reason)
            await BrokerErasureWorker(None, erase, broker=queue).once()
            delivery = erase.await_args.args[0]
            self.assertEqual(delivery.cutoff % 1000000000, 123456789)
            self.assertEqual(delivery.subject, "2001")
            queue.post.assert_awaited_with("jobs/job/"+action, {"lease": "token"})

    async def test_wrong_audience_never_erased(self):
        broker, erase = AsyncMock(), AsyncMock()
        broker.post.return_value = {"id": "job", "lease": "lease", "payload": {
            "type": TYPE, "event_id": "a"*43, "created_at": "2026-01-01T00:00:00Z",
            "discord_user_id": "2001", "pvid": "123"}, "until_ms": 1900000000000}
        with self.assertRaises(QueueError):
            await BrokerErasureWorker(None, erase, broker=broker).once()
        erase.assert_not_awaited()
        self.assertEqual(broker.post.await_count, 1)

    @unittest.skipUnless(os.getenv("TEST_PRIVACY_CHAT_DIR"), "isolated broker only")
    async def test_pv_handoff(self):
        directory = Path(os.environ["TEST_PRIVACY_CHAT_DIR"])
        with patch.dict(os.environ, NATARA_QUEUE_ORIGIN="https://127.0.0.1:19443",
                        NATARA_QUEUE_CA=str(directory/"ca.crt"),
                        NATARA_QUEUE_CERT=str(directory/"client.crt"),
                        NATARA_QUEUE_KEY=str(directory/"client.key")):
            queue = NotificationQueue("account-delete-chat")

        async def erase(delivery, lease):
            lease.check()
            self.assertEqual(delivery.subject, "2001")
            self.seen = True

        self.seen = False
        async with aiohttp.ClientSession() as queue.session:
            await BrokerErasureWorker(None, erase, broker=queue).once()
        self.assertTrue(self.seen)
