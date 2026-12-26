import asyncio
import os
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

import discord

from chat_erasure import QueueError
from discord_service import natara_commands
from fixture_reset import enqueue
from pv_commands import PV_CHAT_TOOL
from service_health import ServiceHealth


def interaction(actor=123, guild=None):
    return NS(user=NS(id=actor), id=123456, guild_id=guild,
              channel=NS(type=discord.ChannelType.private),
              response=NS(is_done=lambda:True, defer=AsyncMock(), edit_message=AsyncMock()),
              followup=NS(send=AsyncMock()))


def linked(pvid=5):
    return {"status": 200, "body": {"data": {"pvid": pvid, "discord_user_id": "123"}}}


catalog = {"status":200,"body":{"data":{"app_srv_name_list":[{"srv_id":4,"name":"Snowfield Test"}]}}}


class ResetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = discord.Client(intents=discord.Intents.none())
        self.addAsyncCleanup(self.client.close)
        self.pv = NS(call=AsyncMock(side_effect=[linked(),catalog,linked()]))
        self.actions = {}
        self.enterContext(patch.dict(os.environ, NATARA_FIXTURE_WORLD_ID="4"))
        self.tree = natara_commands(discord, self.client, ServiceHealth(), self.pv, self.actions)

    async def prompt(self):
        msg = interaction()
        await self.tree.get_command("reset-fixture").callback(msg)
        self.assertIn("Snowfield Test", msg.followup.send.await_args.args[0])
        return msg.followup.send.await_args.kwargs["view"]

    async def test_slash_confirm_rechecks_actor_and_only_queues_once(self):
        with patch("fixture_reset.enqueue",new=AsyncMock(return_value=True)) as queue:
            view = await self.prompt()
            approve = view.children[0].callback
            await approve(interaction(actor=999))
            await approve(interaction(guild=99))
            queue.assert_not_awaited()
            click = interaction()
            await asyncio.gather(approve(click),approve(interaction()))
            queue.assert_awaited_once_with(4,5)
            self.assertIn("confirmed your reset",click.followup.send.await_args.args[0])
            self.assertTrue(view.is_finished())
            self.assertEqual(self.pv.call.await_count,3)

    async def test_skill_can_only_prompt_for_self(self):
        self.assertIn("reset-fixture",PV_CHAT_TOOL["parameters"]["properties"]["action"]["enum"])
        skill = self.actions["reset-fixture"]
        with patch("fixture_reset.enqueue",new=AsyncMock()) as queue:
            await skill(interaction(guild=9),"reset-fixture",chat=True)
            await skill(interaction(),"reset-fixture","6",chat=True)
            await skill(interaction(),"reset-fixture",value='{"pvid":6}',chat=True)
            self.pv.call.assert_not_awaited()
            msg=interaction()
            await skill(msg,"reset-fixture",chat=True)
            view=msg.followup.send.await_args.kwargs["view"]
            await view.children[1].callback(interaction())
            await view.children[0].callback(interaction())
            queue.assert_not_awaited()

    async def test_changed_link_and_disabled_feature(self):
        with patch("fixture_reset.enqueue",new=AsyncMock()) as queue:
            self.pv.call.side_effect=[linked(),catalog,linked(6)]
            view=await self.prompt()
            await view.children[0].callback(interaction())
            with patch.dict(os.environ,NATARA_FIXTURE_WORLD_ID=""):
                await self.actions["reset-fixture"](interaction(),"reset-fixture",chat=True)
            queue.assert_not_awaited()

    async def test_unlinked_player(self):
        self.pv.call.side_effect=[{"status":404,"body":{}}]
        msg=interaction()
        await self.actions["reset-fixture"](msg,"reset-fixture",chat=True)
        self.assertNotIn("view",msg.followup.send.await_args.kwargs)

    async def test_retry_keys_and_payload(self):
        with patch("fixture_reset.NotificationQueue") as broker:
            post = broker.return_value.post = AsyncMock(side_effect=[QueueError("unavailable"),None])
            with self.assertRaises(QueueError):
                await enqueue(4,5)
            broker.assert_called_once_with("fixture-reset-world-4")
            first,second=post.await_args_list
            self.assertEqual(first.kwargs["key"],second.kwargs["key"])
            self.assertEqual(first.args,("submit",{"ttl_seconds":300,"payload":{
                "type":"fixture.reset.v1","server_id":"4","pvid":"5"}}))

    @unittest.skipUnless(os.getenv("TEST_FIXTURE_RESET_CHAT_DIR"),"requires isolated reset broker")
    async def test_live_worker(self):
        certs=Path(os.environ["TEST_FIXTURE_RESET_CHAT_DIR"])
        with patch.dict(os.environ,NATARA_QUEUE_ORIGIN="https://127.0.0.1:18185",
                        NATARA_QUEUE_CA=str(certs/"ca.crt"),NATARA_QUEUE_CERT=str(certs/"client.crt"),
                        NATARA_QUEUE_KEY=str(certs/"client.key")):
            view=await self.prompt()
            click=interaction()
            await view.children[0].callback(click)
            self.assertIn("confirmed your reset",click.followup.send.await_args.args[0])
