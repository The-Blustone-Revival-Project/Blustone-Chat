"""Offline startup and shutdown checks. No real Discord or PV credentials."""
import asyncio
from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from discord_config import Config, read_config
from discord_service import parse_args, run
from scene_service import CUSTOMER_SERVICE


class ModeTests(unittest.TestCase):
    def test_commands(self):
        for args, expected in (([], "combined"), (["serve"], "serve"),
                               (["serve", "--with-workers"], "combined"), (["worker"], "worker")):
            self.assertEqual(parse_args(["--config", "test.json", *args])[1].mode, expected)
        for args in (["worker", "--with-workers"], ["--with-workers"], ["other"]):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                parse_args(args)

    @patch("discord_config.roster_names", return_value={})
    def test_minimal_worker_config(self, _roster):
        with TemporaryDirectory() as d:
            path = Path(d) / "config.json"
            path.write_text(json.dumps({"discord_tokens": {CUSTOMER_SERVICE: "fixture"}}))
            cfg = read_config(path, worker_only=True)
            self.assertFalse(cfg.llm_token)
            self.assertEqual(cfg.tokens, {CUSTOMER_SERVICE: "fixture"})
            with self.assertRaises(ValueError):
                read_config(path)


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_rest_only_workers_and_shutdown(self):
        with TemporaryDirectory() as d:
            root = Path(d)
            client = NS(login=AsyncMock(), close=AsyncMock(), connect=AsyncMock())
            discord = NS(Client=Mock(return_value=client), Intents=NS(none=NS),
                         AllowedMentions=NS(none=lambda: None), LoginFailure=ValueError)
            cfg = Config("", {CUSTOMER_SERVICE: "fixture", "C001": "unused"}, {})
            started = asyncio.Event()
            active = set()

            def task(name):
                async def execute(*args):
                    self.assertTrue(args[-1].is_set())
                    active.add(name)
                    if len(active) == 3:
                        started.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        active.remove(name)
                return execute

            pv = NS(operation_db=root / "pv.sqlite3", expire_exports=task("exports"))
            with (patch("queue_notifications.NotificationQueue"), patch("discord_service.BrokerErasureWorker.run", task("erasure")),
                  patch("discord_service.BrokerNotificationWorker.run", task("notifications")),
                  patch("discord_service.natara_commands") as commands):
                service = asyncio.create_task(run(
                    discord, cfg, {}, {"hunters": []}, {}, [], mode="worker", pv=pv,
                    memory_db=root / "facts.sqlite3", enable_notifications=True, enable_erasure=True))
                try:
                    await asyncio.wait_for(started.wait(), 3)
                    discord.Client.assert_called_once()
                    client.login.assert_awaited_once_with("fixture")
                    client.connect.assert_not_awaited()
                    commands.assert_not_called()
                finally:
                    service.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await service
                client.close.assert_awaited_once()
                self.assertFalse(active)

    async def test_worker_requires_pv(self):
        with self.assertRaisesRegex(ValueError, "bridge"):
            await run(None, None, {}, {}, {}, [], mode="worker")

    async def test_serve_suppresses_enabled_queue_consumers(self):
        with TemporaryDirectory() as d:
            client = NS()
            discord = NS(Client=Mock(return_value=client), Intents=NS(none=NS),
                         AllowedMentions=NS(none=lambda: None))
            cfg = Config("", {CUSTOMER_SERVICE: "fixture"}, {})
            with (patch("discord_service.BrokerErasureWorker") as erasure,
                  patch("discord_service.BrokerNotificationWorker") as notification,
                  patch("discord_service.natara_commands", side_effect=RuntimeError("listener setup")),
                  self.assertRaisesRegex(RuntimeError, "listener setup")):
                await run(discord, cfg, {}, {"hunters": []}, {}, [], mode="serve", pv=NS(),
                          memory_db=Path(d) / "facts.sqlite3", enable_notifications=True, enable_erasure=True)
            erasure.assert_not_called()
            notification.assert_not_called()
