import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock

from account_export import ExportWorker


class AccountExport(unittest.IsolatedAsyncioTestCase):
    async def test_private_upload_before_ack(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "feedback.sqlite3"
            db = sqlite3.connect(path)
            db.executescript("CREATE TABLE feedback(discord_user_id TEXT,recorded_at,original_text);"
                             "INSERT INTO feedback VALUES('100','today','mine'),('200','today','theirs');")
            db.close()
            queue, pv = AsyncMock(), AsyncMock()
            job = {"id": "one", "lease": "abc", "payload": {
                "part_id": "a"*43, "type": "chat.export.v1", "discord_user_id": "100"}}
            worker = ExportWorker(pv, None, path, None, queue)
            for status, expected in [(503, "retry"), (200, "ack"), (410, "ack")]:
                pv.call.return_value = {"status": status}
                queue.post.side_effect = [job, None]
                await worker.once()
                args = pv.call.await_args
                self.assertTrue(args.kwargs["service_queue"])
                self.assertEqual(args.args, ("POST", "/messages/export"))
                data = json.loads(args.kwargs["body"])["data"]
                self.assertEqual(data["feedback"], [{"recorded_at": "today", "original_text": "mine"}])
                queue.post.assert_awaited_with("jobs/one/"+expected, {"lease": "abc"})
