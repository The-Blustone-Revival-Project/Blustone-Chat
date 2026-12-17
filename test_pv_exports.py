import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock

from pv_commands import PVClient


class ExportCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_restart_only_deletes_expired_messages_and_retries_failures(self):
        class HTTPError(Exception):
            status = 503

        class NotFound(HTTPError):
            pass

        discord = NS(HTTPException=HTTPError, NotFound=NotFound)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "operations.sqlite3"
            original = PVClient("bridge", "origin", "ca", "certificate", "key", path)
            original.schedule_export_message(10, 20, 1)
            original.schedule_export_message(10, 21, 2)
            original.schedule_export_message(10, 22, 3)
            original.schedule_export_message(10, 23, 4_000_000_000)
            restarted = PVClient("bridge", "origin", "ca", "certificate", "key", path)
            deletes = {20: AsyncMock(), 21: AsyncMock(side_effect=HTTPError()),
                       22: AsyncMock(side_effect=NotFound()), 23: AsyncMock()}
            channel = NS(get_partial_message=lambda message_id: NS(delete=deletes[message_id]))
            client = NS(get_partial_messageable=Mock(return_value=channel))
            with self.assertLogs("pv_commands", "WARNING"):
                await restarted.delete_expired_exports(discord, client)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT message_id FROM export_messages ORDER BY message_id").fetchall(),
                                 [("21",), ("23",)])
            deletes[23].assert_not_called()
            deletes[21].side_effect = None
            await restarted.delete_expired_exports(discord, client)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT message_id FROM export_messages").fetchall(), [("23",)])
