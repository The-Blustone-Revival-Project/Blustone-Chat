import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock

import discord

from discord_service import natara_commands
from regional_settings import format_offset, labels, matches, parse_offset, schedule
from service_health import ServiceHealth


def click(actor=123, guild=None):
    return NS(user=NS(id=actor), id=456, guild_id=guild, locale="en-US",
              channel=NS(type=discord.ChannelType.private),
              response=NS(is_done=lambda: True, defer=AsyncMock(), edit_message=AsyncMock(),
                          send_modal=AsyncMock()),
              edit_original_response=AsyncMock(), followup=NS(send=AsyncMock()))


def button(view, label):
    return next(b for b in view.children if b.label == label)


class RegionalSettingsTests(unittest.IsolatedAsyncioTestCase):
    def test_search(self):
        self.assertEqual(matches("jp", ["CA", "JP"], labels("ja")), ["JP"])
        self.assertEqual(matches("日本", ["CA", "JP"], labels("ja")), ["JP"])
        self.assertEqual(matches("Tokyo", None, {}), ["Asia/Tokyo"])
        self.assertEqual(matches("New York", None, {}), ["America/New_York"])
        self.assertEqual(matches("UTC", None, {}), ["UTC"])

    def test_signed_minutes(self):
        for minutes in (-720, -210, -30, 0, 345, 525, 765, 840):
            self.assertEqual(parse_offset(format_offset(minutes)), minutes)
        for value in ("UTC+14:01", "-1201", "+12:60", "UTC+99", "5.5", "Tokyo"):
            self.assertIsNone(parse_offset(value))
        self.assertEqual(parse_offset("UTC"), 0)
        self.assertEqual(parse_offset("+0545"), 345)
        self.assertEqual(parse_offset("-3:30"), -210)

    def test_transition_display(self):
        text = schedule({"now_utc": 1800000000, "mode": "manual", "offset_minutes": -300,
                         "next_transition_utc": 1800001500, "next_offset_minutes": -240,
                         "pending_offset_minutes": 0, "effective_at_utc": 1800060000})
        self.assertIn("UTC-05:00", text)
        self.assertIn("UTC-04:00 starts", text)
        self.assertIn("UTC+00:00 starts", text)

    async def menu(self, action, data):
        client = discord.Client(intents=discord.Intents.none())
        self.addAsyncCleanup(client.close)
        response = {"status": 200, "body": {"data": dict(data, pvid=17)}}
        pv = NS(call=AsyncMock(return_value=response), prepare=Mock(), submit=AsyncMock(return_value=response))
        actions = {}
        natara_commands(discord, client, ServiceHealth(), pv, actions)
        await actions[action](click(guild=45), action, chat=True)
        pv.call.assert_not_awaited()
        message = click()
        await actions[action](message, action, chat=True)
        pv.call.assert_awaited_once_with("GET", "/players/me/" + action, actor="123")
        return pv, message.followup.send.await_args.kwargs["view"]

    async def search(self, view, label, value):
        message = click()
        await button(view, label).callback(message)
        modal = message.response.send_modal.await_args.args[0]
        modal.query._value = value
        await modal.on_submit(click())

    async def test_country_needs_owner_confirmation(self):
        pv, view = await self.menu("country", {"country_code": "JP", "changes_remaining": 1,
                                              "supported_country_codes": ["JP", "CA"]})
        await self.search(view, "Choose country", "Canada")
        confirm = button(view, "Use my one change")
        await confirm.callback(click(actor=555))
        await confirm.callback(click(guild=1))
        pv.prepare.assert_not_called()
        await confirm.callback(click())
        await confirm.callback(click())
        pv.submit.assert_awaited_once()
        args = pv.submit.await_args.args
        self.assertEqual(args[1:4], ("123", "PUT", "/players/me/country"))
        self.assertEqual(json.loads(args[4]), {"confirm_pvid": 17, "expected_country_code": "JP",
                                              "country_code": "CA"})

    async def test_schedule(self):
        for query, minutes in ((None, None), ("Tokyo", 540), ("UTC+05:45", 345), ("+00:00", 0), ("-03:30", -210)):
            mode = "automatic" if query is None else "manual"
            pv, view = await self.menu("time-zone", {"mode": "manual", "offset_minutes": 0,
                                                     "revision": 3, "now_utc": 1800000000})
            payload = {"confirm_pvid": 17, "revision": 3, "mode": mode}
            if mode == "automatic":
                await button(view, "Use automatic").callback(click())
            else:
                await self.search(view, "Choose UTC offset", query)
                payload["offset_minutes"] = minutes
            pv.submit.assert_not_awaited()
            pv.submit.return_value = {"status": 409}
            press = click()
            await button(view, "Confirm supply time").callback(press)
            self.assertEqual(json.loads(pv.prepare.call_args.args[4]), payload)
            self.assertEqual(json.loads(pv.submit.await_args.args[4]), payload)
            self.assertIn("Reopen", press.edit_original_response.await_args.kwargs["content"])
