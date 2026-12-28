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

    async def player_details(self, eligible, index=0):
        self.assertIsNone(self.tree.get_command("reset-world"))
        catalog = {"app_srv_name_list": [{"srv_id": 4, "name": "Snowfield Test"}],
                   "app_srv_list": [{"srv_id": 4, "supports_reset": True},
                                    {"srv_id": 7, "supports_reset": False}]}
        self.pv.call.side_effect = [{"status": 200, "body": {"role": "none"}},
                                    {"status": 200, "body": catalog}, eligible, {"status": 200}]
        msg = interaction()
        await self.tree.get_command("servers").callback(msg)
        self.pv.call.assert_awaited_with("GET", "/catalog?language=en")
        view = msg.followup.send.await_args.kwargs["view"]
        sections = [item for item in view.children if isinstance(item, discord.ui.Section)]
        click = interaction()
        await sections[index].accessory.callback(click)
        return click.followup.send.await_args

    async def test_details_reset_only_targets_selected_world(self):
        data = linked()
        data["body"]["data"]["worlds"].insert(0, {"name": "Other", "server_id": 7})
        card = await self.player_details(data)
        button, = card.kwargs["view"].children
        self.assertEqual(button.label, "Reset my save")
        await button.callback(interaction(actor=999))
        await button.callback(interaction(guild=9))
        self.assertEqual(self.pv.call.await_count, 2)
        msg = interaction()
        await button.callback(msg)
        self.pv.call.assert_awaited_with("GET", "/players/me/reset-worlds", actor="123")
        prompt = msg.followup.send.await_args
        self.assertIn("Snowfield Test", prompt.args[0])
        await prompt.kwargs["view"].children[0].callback(interaction())
        self.assertEqual(self.pv.call.await_args.kwargs["body"], b'{"server_id":4,"confirm_pvid":5}')

    async def test_stale_card_never_prompts_for_another_save(self):
        data = linked()
        data["body"]["data"]["worlds"][0]["server_id"] = 7
        card = await self.player_details(data)
        msg = interaction()
        await card.kwargs["view"].children[0].callback(msg)
        self.assertNotIn("view", msg.followup.send.await_args.kwargs)
        self.assertIn("eligible", msg.followup.send.await_args.args[0])

    async def test_world_without_reset_has_no_button(self):
        card = await self.player_details(linked(), index=1)
        self.assertNotIn("view", card.kwargs)

    async def prompt(self):
        msg = interaction()
        await self.actions["reset-world"](msg, "reset-world", chat=True)
        self.assertIn("Snowfield Test", msg.followup.send.await_args.args[0])
        return msg.followup.send.await_args.kwargs["view"]

    async def test_confirm_rechecks_actor_and_only_queues_once(self):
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
        await self.actions["reset-world"](msg, "reset-world", chat=True)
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
