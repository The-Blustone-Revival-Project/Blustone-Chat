import asyncio
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock

import discord

from discord_service import natara_commands
from pv_commands import PV_CHAT_TOOL
from service_health import ServiceHealth


def interaction(actor=123, guild=None):
    return NS(user=NS(id=actor), id=123456, guild_id=guild,
              channel=NS(type=discord.ChannelType.private),
              response=NS(is_done=lambda:True, defer=AsyncMock(), edit_message=AsyncMock()),
              followup=NS(send=AsyncMock()))


def linked(pvid=5):
    return {"status": 200, "body": {"data": {"pvid": pvid, "worlds": [
        {"name": "Snowfield Test", "server_id": 4}]}}}


class ResetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = discord.Client(intents=discord.Intents.none())
        self.addAsyncCleanup(self.client.close)
        self.pv = NS(call=AsyncMock(side_effect=[linked(), {"status": 200}]))
        self.actions = {}
        self.tree = natara_commands(discord, self.client, ServiceHealth(), self.pv, self.actions)

    async def prompt(self):
        msg = interaction()
        await self.tree.get_command("reset-world").callback(msg)
        self.assertIn("Snowfield Test", msg.followup.send.await_args.args[0])
        return msg.followup.send.await_args.kwargs["view"]

    async def test_slash_confirm_rechecks_actor_and_only_queues_once(self):
        view = await self.prompt()
        approve = view.children[0].callback
        await approve(interaction(actor=999))
        await approve(interaction(guild=99))
        self.pv.call.assert_awaited_once_with("GET", "/players/me/reset-worlds", actor="123")
        click = interaction()
        await asyncio.gather(approve(click), approve(interaction()))
        self.assertEqual(self.pv.call.await_count, 2)
        call = self.pv.call.await_args
        self.assertEqual(call.args, ("POST", "/players/me/world-reset"))
        self.assertEqual(call.kwargs["actor"], "123")
        import json
        self.assertEqual(json.loads(call.kwargs["body"]), {"server_id": 4, "confirm_pvid": 5})
        self.assertIn("submitted", click.followup.send.await_args.args[0])

    async def test_choices_require_confirmation(self):
        data = linked()
        data["body"]["data"]["worlds"].append({"name":"Other", "server_id":7})
        self.pv.call.side_effect = [data, {"status":409}]
        msg = interaction()
        await self.tree.get_command("reset-world").callback(msg)
        menu = msg.followup.send.await_args.kwargs["view"].children[0]
        menu._values = ["1"]
        click = interaction()
        await menu.callback(click)
        self.assertIn("Other",click.followup.send.await_args.args[0])
        self.assertEqual(self.pv.call.await_count,1)
        final = interaction()
        await click.followup.send.await_args.kwargs["view"].children[0].callback(final)
        self.assertIn("no longer eligible",final.followup.send.await_args.args[0])

    async def test_skill_can_only_prompt_for_self(self):
        self.assertIn("reset-world",PV_CHAT_TOOL["parameters"]["properties"]["action"]["enum"])
        skill = self.actions["reset-world"]
        await skill(interaction(guild=9),"reset-world",chat=True)
        await skill(interaction(),"reset-world","6",chat=True)
        await skill(interaction(),"reset-world",value='{"pvid":6}',chat=True)
        self.pv.call.assert_not_awaited()
        msg=interaction()
        await skill(msg,"reset-world",chat=True)
        view=msg.followup.send.await_args.kwargs["view"]
        await view.children[1].callback(interaction())
        await view.children[0].callback(interaction())
        self.assertEqual(self.pv.call.await_count,1)

    async def test_unlinked_player(self):
        self.pv.call.side_effect=[{"status":404,"body":{}}]
        msg=interaction()
        await self.actions["reset-world"](msg,"reset-world",chat=True)
        self.assertNotIn("view",msg.followup.send.await_args.kwargs)
