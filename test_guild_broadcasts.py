import asyncio
import os
from pathlib import Path
import secrets
import tempfile
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import discord

from discord_service import natara_reply
from guild_broadcasts import preview_broadcast
from guild_broadcasts import Broadcasts, TYPE, proposal, render, validate


class GuildBroadcasts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)/"state.db"
        self.channel = Mock(spec=discord.TextChannel)
        self.channel.type = discord.ChannelType.text
        self.channel.guild = NS(id=1)
        self.channel.send = AsyncMock()
        self.client = Mock()
        self.client.get_channel.return_value = self.channel
        self.post = AsyncMock()
        self.service = Broadcasts(self.path,self.client,("7",),NS(post=self.post))
        self.service.change(1,2,"maintenance",0,"en")
        self.payload = {"type":TYPE,"kind":"maintenance_started","server_id":"4"}
        now = int(time.time()*1000)
        self.job = {"id":"job","lease":"lease","payload":self.payload,
                    "until_ms":now+60000,"expires_ms":now+90000,"scheduled_ms":now+10}
        self.i = NS(id=41, user=NS(id=7), guild_id=1, channel_id=2, channel=self.channel,
                    permissions=NS(manage_guild=True), app_permissions=NS(send_messages=True),
                    response=AsyncMock(),followup=AsyncMock(),edit_original_response=AsyncMock())

    async def test_manager(self):
        _, view = self.service.confirmation(7, 1, 2, ("subscribe","announcement",0,"en"))
        cmd = view.children[0]
        self.i.permissions.manage_guild = False
        await cmd.callback(self.i)
        self.assertEqual(len(self.service.listing(1)),1)
        self.i.permissions.manage_guild = True
        await cmd.callback(self.i)
        self.assertEqual(len(self.service.listing(1)),2)
        self.assertEqual(self.service.listing(3),[])
        _, view = self.service.confirmation(7, 1, 2, ("clear",None,1,None))
        await view.children[0].callback(self.i)
        self.assertEqual(self.service.listing(1),[])

    async def test_manager_confirmation(self):
        _,view = self.service.confirmation(7,1,2,("subscribe","events",4,"en"))
        self.i.permissions.manage_guild = False
        await view.children[0].callback(self.i)
        self.i.permissions.manage_guild = True
        self.i.guild_id = 22
        await view.children[0].callback(self.i)
        self.assertEqual(len(self.service.listing(1)),1)
        self.i.guild_id = 1
        await view.children[0].callback(self.i)
        self.assertEqual(len(self.service.listing(1)),2)

    async def test_platform(self):

        self.i.channel = NS(type=discord.ChannelType.private)
        self.i.guild_id = None
        self.i.user.id = 8
        await preview_broadcast(self.service,self.i,announcement="Update")
        self.assertNotIn("view",self.i.response.send_message.await_args.kwargs)
        self.i.user.id = 7
        await preview_broadcast(self.service,self.i,announcement="Update",minutes=12)
        button = self.i.response.send_message.await_args.kwargs["view"].children[0]
        self.i.user.id = 8
        await button.callback(NS(user=NS(id=9), response=AsyncMock()))
        self.post.assert_not_awaited()
        self.i.user.id = 7
        self.post.return_value={"id":"queued"}
        await asyncio.gather(button.callback(self.i),button.callback(self.i))
        self.post.assert_awaited_once()
        self.assertEqual(self.post.await_args.args[1]["ttl_seconds"],720)

    async def test_world_owner_scope_and_transfer(self):
        self.i.guild_id = None
        self.i.channel = NS(type=discord.ChannelType.private)
        self.i.user.id = 8
        rows = [dict(type="platform", id="pv", permission="registrar"),
                dict(type="world", id="4", permission="owner", names={"en":"Test"})]
        pv = NS(call=AsyncMock(return_value=dict(status=200, body=dict(data=rows))))
        self.service.pv = pv
        for fields in (dict(announcement="News"), dict(world=9, world_announcement="News"),
                       dict(platform_maintenance="Update"), dict(world=4, event="hot_deal")):
            await preview_broadcast(self.service, self.i, **fields)
            self.assertNotIn("view", self.i.response.send_message.await_args.kwargs)
        self.i.followup.send.assert_not_awaited()
        await preview_broadcast(self.service, self.i, world=4, world_announcement="News")
        button = self.i.followup.send.await_args.kwargs["view"].children[0]
        rows.pop()
        await button.callback(self.i)
        pv.call.assert_awaited_with("GET", "/resources", actor="8")
        self.post.assert_not_awaited()
        self.assertIsNone(self.i.edit_original_response.await_args.kwargs["view"])

    async def test_owner_success_and_pv_owner_permissions(self):
        self.i.guild_id = None
        self.i.channel = NS(type=discord.ChannelType.private)
        self.i.user.id = 8
        rows = [dict(type="world", id="4", permission="owner", names={"en":"Test"})]
        self.service.pv = NS(call=AsyncMock(return_value=dict(status=200, body=dict(data=rows))))
        self.post.return_value = {"id":"queued"}
        await preview_broadcast(self.service, self.i, world=4, world_announcement="News")
        button = self.i.followup.send.await_args.kwargs["view"].children[0]
        await button.callback(self.i)
        self.assertEqual(self.post.await_args.args[1]["payload"],
                         dict(type=TYPE,kind="world_announcement",server_id="4",text="News"))
        self.assertEqual(self.service.pv.call.await_count, 2)
        rows[0]["permission"] = "administrator"
        rows.append(dict(type="platform", id="pv", permission="owner"))
        await preview_broadcast(self.service, self.i, world=4, world_announcement="New notice")
        self.assertEqual(self.i.followup.send.await_count, 2)
        await preview_broadcast(self.service, self.i, announcement="Platform news")
        confirm = self.i.response.send_message.await_args.kwargs["view"].children[0]
        self.service.pv.call.side_effect = OSError("offline")
        await confirm.callback(self.i)
        self.post.assert_awaited_once()

    async def test_chat_skill(self):
        with patch("discord_service.respond",return_value=("ok",{})) as model:
            natara_reply("Which updates?", "ok", direct_message=False, operating_characters=[],
                         key="fake", broadcasts_enabled=True,broadcast_lookup=lambda:self.service.listing(1,2))
            functions = model.call_args.kwargs["functions"]
            self.assertEqual([spec["name"] for spec,_ in functions],["current_channel_broadcasts"])
            self.assertIn("maintenance",functions[0][1]({}))
        self.assertIsNone(proposal(dict(action="subscribe",topic="announcement",world=1,language="en")))

    async def test_health_incident_retries_and_waits_for_sustained_recovery(self):
        from datetime import datetime, timezone, timedelta
        from chat_erasure import QueueError
        from service_health import platform_observation
        start = datetime.now(timezone.utc) - timedelta(minutes=20)

        def report(minute, pv="operational", transport="operational", planned=False):
            stamp = (start + timedelta(minutes=minute)).isoformat()
            return dict(generated_at=stamp, catalog=dict(state="available", checked_at=stamp,
                                                        platform_maintenance=planned),
                        services=[dict(id=k, checked_at=stamp, state=v) for k,v in
                                  (("pv",pv), ("transport",transport), ("mail","unavailable"))])

        self.assertIsNone(platform_observation(report(1)))
        self.assertIsNone(platform_observation(report(20, planned=None)))
        self.assertIsNone(platform_observation(report(20, pv="unknown")))
        self.assertEqual(platform_observation(report(20, transport="unavailable", planned=None))[0],
                         "platform_unavailable")
        self.assertEqual(platform_observation(report(20, planned=True))[0], "platform_maintenance_started")
        self.post.side_effect = [QueueError("unavailable"), {"id":"1"}, {"id":"2"}, {"id":"3"}]
        service = self.service
        async def observe(minute, **kwargs):
            with patch("guild_broadcasts.platform_observation",
                       return_value=platform_observation(report(minute, **kwargs), start+timedelta(minutes=minute))):
                await service.observe_platform({})
        await observe(0)
        self.post.assert_not_awaited()
        await observe(1, pv="unavailable")
        service = Broadcasts(self.path, self.client, (), self.service.broker)
        await observe(2, transport="unavailable")
        self.assertEqual(self.post.await_args_list[0].kwargs["key"], self.post.await_args_list[1].kwargs["key"])
        await observe(3, planned=True)
        await observe(4)
        await observe(5, planned=None)
        for minute in range(6,11):
            await observe(minute)
        self.assertEqual(self.post.await_count, 2)
        await observe(11)
        await observe(12, planned=True)
        kinds = [call.args[1]["payload"]["kind"] for call in self.post.await_args_list]
        self.assertEqual(kinds, ["platform_unavailable", "platform_unavailable",
                                 "platform_maintenance_completed", "platform_maintenance_started"])

    async def test_platform_maintenance_is_independent_and_localized(self):
        self.assertIsNone(proposal(dict(action="subscribe", topic="platform_maintenance", world=4, language="ja")))
        with self.assertRaises(ValueError):
            self.service.change(1, 2, "platform_maintenance", 4, "en")
        self.service.change(1, 2, "platform_maintenance", 0, "ja")
        self.service.change(1, 3, "announcement", 0, "en")
        payload = dict(type=TYPE, kind="platform_maintenance_started")
        self.post.side_effect = [dict(self.job, payload=payload, scheduled_ms=int(time.time()*1000)+1), None]
        await self.service.once()
        self.channel.send.assert_awaited_once()
        self.assertIn("メンテナンス", self.channel.send.await_args.args[0])
        self.assertIn("Platform maintenance", self.channel.send.await_args.args[0])
        self.assertIn("available again", render(dict(payload, kind="platform_maintenance_completed")))
        self.assertIn("Tomorrow", render(dict(type=TYPE, kind="platform_maintenance", text="Tomorrow")))
        with self.assertRaises(ValueError):
            validate(dict(payload, server_id="4"))

    async def test_world_announcement_routing_and_confirmation(self):
        self.service.change(1, 2, "world_announcement", 0, "en")
        self.service.change(1, 2, "world_announcement", 4, "ja")
        self.service.change(1, 3, "world_announcement", 8, "en")
        self.service.change(1, 4, "announcement", 0, "en")
        self.job["scheduled_ms"] = int(time.time()*1000)+1
        payload = dict(type=TYPE, kind="world_announcement", server_id="4", text="Welcome!")
        self.assertEqual(self.service.targets(self.job, *validate(payload)), {("1","2"):"ja"})
        self.assertIn("Test", render(payload, name="Test"))
        self.i.guild_id = None
        self.i.channel = NS(type=discord.ChannelType.private)
        for invalid in (dict(world_announcement="Missing"), dict(announcement="Wrong",world=4),
                        dict(platform_maintenance="Wrong",world=4), dict(world_announcement=" ",world=4)):
            with self.assertRaises(ValueError):
                await preview_broadcast(self.service, self.i, **invalid)
        await preview_broadcast(self.service, self.i, world_announcement="Welcome!",world=4)
        self.post.assert_not_awaited()
        button = self.i.followup.send.await_args.kwargs["view"].children[0]
        self.post.return_value = {"id":"queued"}
        await button.callback(self.i)
        self.assertEqual(self.post.await_args.args[1]["payload"], payload)

    async def test_world_locale_and_receipts(self):
        self.service.change(1,2,"maintenance",4,"ja")
        self.service.change(1,3,"maintenance",8,"en")
        self.job["scheduled_ms"]=int(time.time()*1000)+1
        self.post.side_effect=[self.job,None,self.job,None]
        await self.service.once()
        await Broadcasts(self.path,self.client,(),self.service.broker).once()
        self.channel.send.assert_awaited_once()
        self.assertIn("メンテナンス",self.channel.send.await_args.args[0])
        self.assertFalse(self.channel.send.await_args.kwargs["allowed_mentions"].everyone)

    async def test_localized_world_title(self):
        pv = NS(call=AsyncMock(return_value={"status":200,"body":{"data":{"app_srv_name_list":[
            {"srv_id":1,"name":"Other"}, {"srv_id":4,"name":"**テスト** @everyone"}
        ]}}}))
        service=Broadcasts(self.path,self.client,(),self.service.broker,pv=pv)
        service.change(1,2,"maintenance",4,"ja")
        self.job["scheduled_ms"]=int(time.time()*1000)+1
        self.post.side_effect=[self.job,None]
        await service.once()
        pv.call.assert_awaited_once_with("GET","/catalog?language=ja")
        message=self.channel.send.await_args.args[0]
        self.assertIn("テスト",message)
        self.assertNotIn("@everyone",message)
        self.assertNotIn("World #",message)

    async def test_partial_failure(self):
        other=NS(guild=NS(id=1),type=discord.ChannelType.text,send=AsyncMock(side_effect=[OSError(),None]))
        self.client.get_channel.side_effect=lambda i: self.channel if i==2 else other
        self.service.change(1,3,"maintenance",0,"en")
        self.job["scheduled_ms"]=int(time.time()*1000)+1
        self.post.side_effect=[self.job,None,self.job,None]
        await self.service.once()
        self.assertEqual(self.post.await_args.args[0],"jobs/job/retry")
        await self.service.once()
        self.channel.send.assert_awaited_once()
        self.assertEqual(other.send.await_count,2)
        self.assertEqual(self.post.await_args.args[0],"jobs/job/ack")

    async def test_isolation(self):
        for change in ({"recipient_discord_id":"123"},{"kind":"account_suspended"},{"kind":"msg_receive"},
                       {"text":"unsolicited"},{"kind":"maintenance_entry_denied"}):
            with self.assertRaises(ValueError):
                validate(dict(self.payload,**change))
        self.post.side_effect=[self.job,None]
        self.channel.guild.id=99
        await self.service.once()
        self.channel.send.assert_not_awaited()

    async def test_deadline_and_new_subscriber(self):
        self.post.side_effect=[dict(self.job,scheduled_ms=1),None,self.job,None]
        await self.service.once()
        self.payload.update(kind="maintenance_reminder",maintenance_starts_at="2001-01-01T01:00:00Z")
        await self.service.once()
        self.channel.send.assert_not_awaited()

    @unittest.skipUnless(os.getenv("CHAT_TEST_QUEUE_DIR"),"requires local disposable broker")
    async def test_real_queue(self):
        root=Path(os.environ["CHAT_TEST_QUEUE_DIR"]).resolve()/"chat"
        with patch.dict(os.environ,NATARA_QUEUE_ORIGIN="https://127.0.0.1:19443",
                        NATARA_QUEUE_CA=str(root/"ca.crt"),NATARA_QUEUE_CERT=str(root/"client.crt"),
                        NATARA_QUEUE_KEY=str(root/"client.key")):
            service=Broadcasts(self.path,self.client,("7",))
        service.change(1,2,"announcement",0,"en")
        payload={"type":TYPE,"kind":"announcement","text":"Test @everyone"}
        await service.publish(payload,secrets.token_hex(16),5)
        async with aiohttp.ClientSession() as session:
            service.broker.session=session
            await service.once()
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.channel.send.await_args.args[0],render(payload))
