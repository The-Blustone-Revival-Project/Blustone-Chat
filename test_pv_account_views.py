import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from discord_service import create_pv_views, natara_reply
from resource_tools import BINDINGS, DISCOVER
from pv_commands import error_message, schedule_fields
from service_health import ServiceHealth


class AccountViewTests(unittest.IsolatedAsyncioTestCase):
    async def test_preferred_world_is_private_and_requires_player_click(self):
        client = discord.Client(intents=discord.Intents.none())
        self.addAsyncCleanup(client.close)
        rows = [{"srv_id":i, "state":5 if i == 2 else 1} for i in range(1,15)]
        catalog = {"app_srv_list":rows, "app_srv_name_list":[{"srv_id":14,"name":"Test"}]}
        saved = {"status":200, "body":{"data":{"server_id":14}}}
        pv = NS(call=AsyncMock(side_effect=[
            {"status":200, "body":{"data":{"server_id":2}}},
            {"status":200, "body":{"data":catalog}}]), prepare=Mock(),
            submit=AsyncMock(side_effect=[
                {"status":409,"body":{"error":{"code":"world_unavailable"}}}, saved]))
        actions = {}
        create_pv_views(discord, pv, actions)

        def click(actor=123, guild=None):
            return NS(user=NS(id=actor), id=123456, guild_id=guild,
                      channel=NS(type=discord.ChannelType.private),
                      response=NS(is_done=lambda:True, defer=AsyncMock(),edit_message=AsyncMock()),
                      edit_original_response=AsyncMock(),followup=NS(send=AsyncMock()))

        msg = click()
        await actions["preferred-world"](msg, "preferred-world", chat=True)
        pv.call.assert_any_await("GET", "/players/me/preferred-world", actor="123")
        view = msg.followup.send.await_args.kwargs["view"]
        self.assertIn("unavailable",msg.followup.send.await_args.args[0])
        self.assertFalse(any(b.label.startswith("#2 ") for b in view.children))
        await next(b for b in view.children if b.label=="Next").callback(msg)
        button = next(b for b in view.children if b.label=="#14 · Test")
        await button.callback(click(456))
        await button.callback(click(guild=123))
        pv.submit.assert_not_awaited()
        await button.callback(msg)
        self.assertIn("unavailable",msg.followup.send.await_args.args[0])
        await button.callback(click())
        args = pv.submit.await_args.args
        self.assertEqual(args[1:4], ("123","PUT","/players/me/preferred-world"))
        self.assertEqual(json.loads(args[4]), {"server_id":14})
        self.assertTrue(view.is_finished())

        pv.call.side_effect = [saved, {"status":503,"body":{}}]
        pv.submit.side_effect = [{"status":200,"body":{"data":{"server_id":None}}}]
        await actions["preferred-world"](msg, "preferred-world", chat=True)
        clear = msg.followup.send.await_args.kwargs["view"].children[0]
        self.assertEqual(clear.label,"Automatic")
        await clear.callback(click())
        self.assertEqual(json.loads(pv.submit.await_args.args[4]), {"server_id":None})


    async def test_operator_agreement_requires_owner_confirmation_for_exact_edition(self):
        client = discord.Client(intents=discord.Intents.none())
        self.addAsyncCleanup(client.close)
        world = {"server": {"id": 7, "owner_discord_id": "123"}, "operator_agreement_accepted": False}
        agreement = {"url": "https://example.invalid/agreement-v1.html", "version": "1", "sha256": "a" * 64}
        revision = '"10"'

        async def call(method, path, **kwargs):
            if path == "/operator-agreement":
                self.assertEqual(kwargs, {})
            data = {"/servers/7": world, "/me": {"role": "pv_owner"}, "/operator-agreement": agreement}[path]
            return {"status": 200, "etag": revision, "body": {"data": data}}

        pv = NS(call=AsyncMock(side_effect=call), prepare=Mock(), submit=AsyncMock(side_effect=[
            {"status": 412, "body": {}},
            {"status": 200, "body": {"data": {"operator_agreement_accepted": True}}},
        ]))
        actions = {}
        create_pv_views(discord, pv, actions)

        def interaction(user_id, message_id):
            return NS(user=NS(id=user_id), id=message_id, guild_id=None, channel=NS(type=discord.ChannelType.private),
                      response=NS(is_done=lambda: True, defer=AsyncMock()), followup=NS(send=AsyncMock()))

        non_owner = interaction(456, 101)
        await actions["operator-agreement"](non_owner, "operator-agreement", "7", chat=True)
        self.assertIn("Only the current world owner", non_owner.followup.send.call_args.args[0])
        owner = interaction(123, 102)
        await actions["operator-agreement"](owner, "operator-agreement", "7", chat=True)
        self.assertIn(agreement["url"], owner.followup.send.call_args.args[0])
        button = owner.followup.send.call_args.kwargs["view"].children[0]
        self.assertEqual(button.label, "Accept operator agreement")
        await button.callback(non_owner)
        pv.submit.assert_not_awaited()
        pv.prepare.assert_not_called()
        agreement.update(url="https://example.invalid/agreement-v2.html", version="2", sha256="b" * 64)
        revision = '"11"'
        click = interaction(123, 103)
        await button.callback(click)
        first = pv.submit.call_args.args
        self.assertEqual(first[:4], ("discord_102", "123", "PUT", "/servers/7/operator-agreement"))
        self.assertEqual(json.loads(first[4]), {"version": "1", "sha256": "a" * 64, "accepted": True})
        self.assertEqual(first[5], "10")
        self.assertIn(agreement["url"], click.followup.send.call_args.args[0])
        fresh = click.followup.send.call_args.kwargs["view"].children[0]
        await fresh.callback(click)
        second = pv.submit.call_args.args
        self.assertEqual(second[0], "discord_103")
        self.assertEqual(json.loads(second[4]), {"version": "2", "sha256": "b" * 64, "accepted": True})
        self.assertEqual(second[5], "11")
        self.assertIn("accepted for world #7", click.followup.send.call_args.args[0])

    async def test_published_links_use_pv_locale_and_have_no_fallback(self):
        client = discord.Client(intents=discord.Intents.none())
        url = "https://example.invalid/ja/page?from=discord"
        pv = NS(call=AsyncMock(return_value={"status": 200, "body": {"data": {"url": url, "language": "ja"}}}))
        tree = create_pv_views(discord, pv)
        interaction = NS(guild_id=None, channel=NS(type=discord.ChannelType.private), user=NS(id=123), locale="ja",
                         response=NS(is_done=lambda: False, send_message=AsyncMock(), defer=AsyncMock()),
                         followup=NS(send=AsyncMock()))
        await tree.get("account")(interaction)
        menu = interaction.response.send_message.call_args.kwargs["view"]
        buttons = {button.label: button for button in menu.children}
        for name, label in (("privacy", "Privacy Policy"), ("terms", "Terms of Service")):
            self.assertIsNone(tree.get(name))
            await buttons[label].callback(interaction)
            pv.call.assert_awaited_with("GET", f"/policies/{name}?language=ja")
            self.assertIn(f"<{url}>", interaction.response.send_message.call_args.args[0])
        pv.call.reset_mock()
        await buttons["How to link Discord"].callback(interaction)
        pv.call.assert_not_awaited()
        instructions = interaction.response.send_message.call_args.args[0]
        self.assertIn("My Info", instructions)
        self.assertIn("separate account", instructions)
        self.assertNotIn("http", instructions)
        pv.call.return_value = {"status": 503, "body": {"error": {"code": "policy_unavailable"}}}
        await buttons["Privacy Policy"].callback(interaction)
        self.assertEqual(interaction.response.send_message.call_args.args[0],
                         "The Privacy Policy link is currently unavailable.")
        await client.close()

    def test_world_scheduling_preserves_rfc3339_and_requires_future_expiry(self):
        self.assertEqual(schedule_fields("maintenance", "2027-01-15T18:30:00+09:00"),
                         {"starts_at": "2027-01-15T18:30:00+09:00"})
        self.assertEqual(schedule_fields("new", "2099-01-15T18:30:00Z"),
                         {"enabled": True, "expiration_mode": "at", "expires_at": "2099-01-15T18:30:00Z"})
        for invalid in ("2027-01-15 18:30", "2027-02-30T18:30:00Z", "2027-01-15T18:30:00+09:60",
                        "2027-01-15T18:30:00+0900"):
            with self.assertRaises(ValueError):
                schedule_fields("maintenance", invalid)
        with self.assertRaisesRegex(ValueError, "future"):
            schedule_fields("new", "2000-01-15T18:30:00Z")

    async def test_world_list_details_and_owner_toggle(self):
        client = discord.Client(intents=discord.Intents.none())
        world = {"server": {"id": 1, "owner_discord_id": "123", "disabled": False,
                            "new": True, "new_expires_at": "2027-01-15T09:30:00Z",
                            "localizations": {"en": {"name": "Test World"}},
                            "health": {"status": "unhealthy"}},
                 "client_state": 5, "manual_maintenance_active": False}

        permissions = {"role": "server_owner"}

        async def call(method, path, **kwargs):
            data = {"/servers": [world], "/servers/1": world, "/me": permissions}[path]
            return {"status": 200, "etag": '"7"', "body": {"data": data}}

        async def submit(*args):
            if args[2] == "PATCH":
                world["server"].update(json.loads(args[4]))
            else:
                world["manual_maintenance_active"] = True
            return {"status": 200}

        pv = NS(call=AsyncMock(side_effect=call), prepare=Mock(), submit=AsyncMock(side_effect=submit))
        command = create_pv_views(discord, pv).get("servers")
        interaction = NS(guild_id=None, channel=NS(type=discord.ChannelType.private), user=NS(id=123), id=111,
                         response=NS(is_done=lambda: False, send_message=AsyncMock(), defer=AsyncMock(),
                                     send_modal=AsyncMock()),
                         followup=NS(send=AsyncMock()), edit_original_response=AsyncMock())
        await command(interaction)
        menu_call = interaction.response.send_message.call_args
        self.assertIn("Blustone game worlds", menu_call.args[0])
        buttons = {child.label: child for child in menu_call.kwargs["view"].children}
        self.assertNotIn("World details", buttons)
        self.assertNotIn("Edit world", buttons)
        self.assertNotIn("Change owner", buttons)
        await buttons["List worlds"].callback(interaction)
        listing = interaction.response.send_message.call_args.kwargs["view"]
        section = next(item for item in listing.children if isinstance(item, discord.ui.Section))
        self.assertIn("Test World", section.children[0].content)
        self.assertNotIn("Maintenance", section.children[0].content)
        await section.accessory.callback(interaction)
        details = interaction.response.send_message.call_args.kwargs["view"]
        self.assertNotIn("Readiness", interaction.response.send_message.call_args.args[0])
        self.assertIn("The world isn’t responding.", interaction.response.send_message.call_args.args[0])
        self.assertNotIn("Clear it manually", interaction.response.send_message.call_args.args[0])
        self.assertIn("**New expires** · <t:", interaction.response.send_message.call_args.args[0])
        controls = {item.label: item for item in details.children}
        self.assertNotIn("Reset my save", controls)
        self.assertIn("Edit world", controls)
        self.assertIn("Send supplies", controls)
        self.assertIn("Send game mail", controls)
        self.assertTrue(controls["Crowded · Off"].disabled)
        self.assertTrue(controls["New · On"].disabled)
        self.assertNotIn("Change owner", controls)
        await controls["Schedule maintenance"].callback(interaction)
        form = interaction.response.send_modal.call_args.args[0]
        self.assertIn("+09:00", form.children[0].placeholder)
        await controls["Maintenance · Off"].callback(interaction)
        self.assertEqual(pv.submit.call_args.args[3:], ("/servers/1/maintenance", b'{"enabled":true}', "7"))
        updated = interaction.edit_original_response.call_args.kwargs["view"]
        self.assertIn("Maintenance · On", [item.label for item in updated.children])
        self.assertIn("Clear it manually", interaction.edit_original_response.call_args.kwargs["content"])
        for label, field in (("Save reset", "supports_reset"), ("Account export", "supports_export"), ("Account deletion", "supports_deletion")):
            control = next(item for item in updated.children if item.label == label + " · Off")
            self.assertFalse(control.disabled)
            await control.callback(interaction)
            self.assertEqual(pv.submit.call_args.args[2:], ("PATCH", "/servers/1",
                             ('{"' + field + '":true}').encode(), "7"))
            updated = interaction.edit_original_response.call_args.kwargs["view"]
        self.assertIn("Reset my save", [item.label for item in updated.children])
        permissions["role"] = "pv_owner"
        await section.accessory.callback(interaction)
        owner_view = interaction.response.send_message.call_args.kwargs["view"]
        change_owner = next(item for item in owner_view.children if item.label == "Change owner")
        await change_owner.callback(interaction)
        self.assertIn("Discord user ID", interaction.response.send_modal.call_args.args[0].children[0].label)
        world["server"]["owner_discord_id"] = "456"
        await section.accessory.callback(interaction)
        other = interaction.response.send_message.call_args.kwargs["view"]
        self.assertNotIn("Send supplies", [item.label for item in other.children])
        self.assertNotIn("Send game mail", [item.label for item in other.children])
        await client.close()

    async def test_guild_supply_tool_is_scoped(self):
        with patch("discord_service.respond", return_value=("ok", {})) as model:
            natara_reply("Drop fuel", "ok", direct_message=False, operating_characters=[],
                         key="fake", supply_proposal=Mock(), private_tools=((DISCOVER, Mock()),))
            names = [spec["name"] for spec, _ in model.call_args.kwargs["functions"]]
            self.assertEqual(names, ["propose_world_supplies"])

    async def test_guild_supply_review_and_fanfare(self):
        from world_supplies import guild_supply_review

        channel = NS(send=AsyncMock())
        def click(user=1, guild=2, room=3):
            return NS(user=NS(id=user), guild_id=guild, channel_id=room, channel=channel,
                      response=NS(send_message=AsyncMock(), defer=AsyncMock(), edit_message=AsyncMock()),
                      followup=NS(send=AsyncMock()))

        for audience, success in [("all", True), ("player", True), ("login", False)]:
            channel.send.reset_mock()
            def ok(data):
                return {"status": 200, "body": {"data": data}}
            pv = NS(call=AsyncMock(side_effect=[
                ok({"role":"server_owner"}),
                ok([{"server":{"id":4, "localizations":{"en":{"name":"Test"}}, "owner_discord_id":"1"}}]),
                ok({"confirm":"secret", "claim_seconds":604800}),
                ok({"state":"submitted", "job_id":"internal-job"}) if success else {"status":403},
            ]))
            fields = dict(audience=audience, fuel=1000, message="Private title")
            if audience == "player":
                fields["nickname"] = "Scout"
            else:
                fields["duration_seconds"] = 86400
            text, view = guild_supply_review(1, 2, 3, {"world":"Test", **fields}, pv)
            self.assertNotIn("Scout", text)
            review = view.children[0].callback
            for invalid in (click(user=9), click(guild=8), click(room=4)):
                await review(invalid)
                self.assertTrue(invalid.response.send_message.call_args.kwargs["ephemeral"])
            pv.call.assert_not_awaited()
            original = click()
            await review(original)
            original.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            preview = original.followup.send.call_args
            self.assertTrue(preview.kwargs["ephemeral"])
            self.assertIn("1,000 Fuel", preview.args[0])
            confirm = preview.kwargs["view"].children[0].callback
            await confirm(click(user=9))
            await confirm(click(room=4))
            self.assertEqual(pv.call.await_count, 3)
            channel.send.assert_not_awaited()
            owner = click()
            await confirm(owner)
            await confirm(owner)
            self.assertEqual(pv.call.await_count, 4)
            self.assertTrue(owner.followup.send.call_args.kwargs["ephemeral"])
            if not success:
                channel.send.assert_not_awaited()
                continue
            channel.send.assert_awaited_once()
            announcement = channel.send.call_args.args[0]
            self.assertIn("Test", announcement)
            for private in ("Scout", "internal-job", "secret", "Private title"):
                self.assertNotIn(private, announcement)
            self.assertEqual("1,000 Fuel" in announcement, audience == "all")

    async def test_natural_supply_preview(self):
        client = discord.Client(intents=discord.Intents.none())
        self.addAsyncCleanup(client.close)
        server = {"id": 4, "owner_discord_id": "123", "localizations": {"en": {"name": "Test"}}}
        worlds = [{"server": server}]
        posted = []

        async def call(method, path, **kwargs):
            self.assertEqual(kwargs["actor"], "123")
            if path == "/me":
                data = {"role": "pv_owner"}
            elif path == "/servers":
                data = worlds
            else:
                self.assertEqual((method, path), ("POST", "/players/me/world-supplies"))
                posted.append(json.loads(kwargs["body"]))
                data = ({"state": "submitted", "job_id": "example"} if "confirm" in posted[-1]
                        else {"confirm": "proof", "claim_seconds": 604800})
            return {"status": 200, "body": {"data": data}}

        def event(actor=123, guild=None):
            return NS(user=NS(id=actor), guild_id=guild, channel=NS(type=discord.ChannelType.private),
                      response=NS(is_done=lambda: True, defer=AsyncMock(), edit_message=AsyncMock()),
                      followup=NS(send=AsyncMock()))

        actions = {}
        pv = NS(call=AsyncMock(side_effect=call))
        create_pv_views(discord, pv, actions)
        skill = actions["send-supplies"]

        async def ask(msg, fields, target="Test"):
            await skill(msg, "send-supplies", target, json.dumps(fields), chat=True)

        fields = dict(audience="all", fuel=1000, duration_seconds=172800, message="Thanks!",
                      starts_at="2035-01-01T09:00:00+09:00")
        await ask(event(guild=5), fields)
        pv.call.assert_not_awaited()
        await ask(event(), dict(fields, confirm="forged"))
        await ask(event(), dict(fields, audience="login", duration_seconds=0))
        await ask(event(), dict(fields, fuel=True))
        await ask(event(), dict(fields, nickname="Scout"))
        await ask(event(), dict(fields, audience="player"))
        await ask(event(), fields, "Te")
        server["owner_discord_id"] = "456"
        await ask(event(), fields)
        server["owner_discord_id"] = "123"
        worlds.append({"server": dict(server, id=5)})
        await ask(event(), fields)
        self.assertEqual(posted, [])
        worlds.pop()
        msg = event()
        await ask(msg, fields, "test")
        self.assertEqual(len(posted), 1)
        self.assertNotIn("confirm", posted[0])
        self.assertEqual(posted[0]["ends_at"] - posted[0]["starts_at"], 172800)
        self.assertEqual(posted[0]["server_id"], 4)
        self.assertEqual(posted[0]["free_manda"], 0)
        prompt = msg.followup.send.await_args
        self.assertIn("1,000 Fuel", prompt.args[0])
        confirm = prompt.kwargs["view"].children[0]
        await confirm.callback(event(456))
        self.assertEqual(len(posted), 1)
        await confirm.callback(event())
        await confirm.callback(event())
        self.assertEqual(posted, [posted[0], dict(posted[0], confirm="proof")])
        await ask(event(), dict(audience="player", nickname="Scout", free_manda=25), "4")
        self.assertEqual(posted[-1]["nickname"], "Scout")
        await ask(event(), dict(audience="login", fuel=25, duration_seconds=3600))
        self.assertIn("ends_at", posted[-1])
        self.assertNotIn("starts_at", posted[-1])

        # Editing after a preview makes the older button inert.
        from resource_tools import DeliveryDraft, SUPPLIES
        draft = DeliveryDraft(SUPPLIES)
        draft.update(dict(mode="new", world="Test", **fields))
        msg = event()
        msg.delivery_version = (draft, draft.fields)
        await ask(msg, fields)
        old = msg.followup.send.await_args.kwargs["view"].children[0]
        count = len(posted)
        draft.update(dict(mode="revise", fuel=500))
        await old.callback(event())
        self.assertEqual(len(posted), count)
        self.assertEqual(draft.fields["fuel"], 500)

    async def test_inventory_list_form_and_skill(self):
        from world_supplies import ItemForm, preview_chat_supply, resolve_items
        names = {"GC2":"Recruitment Request", "GC8":"Recruitment Request", "AIRSHIP_TICKET":"Helium Capsule"}
        for invalid in ({"Recruitment Request":1}, {"unknown":1}, {"GC2":0}, {"GC2":True},
                        {"GC2":1, "gc2":2}, {"Manda":100001}, {"AIRSHIP_TICKET":2, "Helium Capsule":3}):
            with self.assertRaises(ValueError):
                resolve_items({"fuel":0, "free_manda":0}, invalid, names)
        event = NS(user=NS(id=123), guild_id=None, channel=NS(type=discord.ChannelType.private),
                   response=NS(defer=AsyncMock()))
        send = AsyncMock()
        posted = []
        async def call(method, path, **kwargs):
            if path == "/servers":
                data = [{"server":{"id":4, "localizations":{"en":{"name":"Test"}}, "owner_discord_id":"123"}}]
            elif path == "/players/me":
                self.assertEqual(kwargs["actor"], "123")
                data = {"display_name":"Scout"}
            else:
                payload = json.loads(kwargs["body"])
                if payload["audience"]=="catalog":
                    data = {"items":names}
                else:
                    posted.append(payload)
                    data = {"confirm":"proof", "claim_seconds":604800}
            return {"status":200, "body":{"data":data}}
        pv = NS(call=AsyncMock(side_effect=call))
        form = ItemForm("123",4,"Test","all",pv,send,names)
        self.assertLessEqual(len(form.children),5)
        form.lines._value = "Manda 15\nFuel 20\nGC2 2\nHelium Capsule 10"
        await form.on_submit(event)
        self.assertEqual(posted[0], {"server_id":4, "audience":"all", "fuel":20, "free_manda":15,
                                     "items":{"GC2":2,"AIRSHIP_TICKET":10}})
        text = send.call_args.args[1]
        self.assertIn("15 Manda",text)
        self.assertNotIn("Free Manda",text)
        self.assertIn("GC2",text)
        await preview_chat_supply(event,"Test",json.dumps({"audience":"all","items":{"helium capsule":2}}),pv,send)
        self.assertEqual(posted[1]["items"], {"AIRSHIP_TICKET":2})
        self.assertNotIn("0 Fuel",send.call_args.args[1])

        names.update({"local_gerard_trace":"Gerard Traces", "local_library_trace_001":"Lantern Traces",
                      "local_library_trace_009":"Captain Traces", "local_library_trace_001_1":"Awakened Traces",
                      "local_rupee_coupon":"Rupee coupon", "STP1":"Trace Magnifier"})
        matcher = AsyncMock(side_effect=[[""], ["RANDOM_TRACE", "local_rupee_coupon"]])
        async def ask(items):
            await preview_chat_supply(event, "Test", json.dumps({"audience":"self", "items":items}), pv, send,
                                      matcher=matcher)

        await ask({"unknown ticket":1})
        self.assertNotIn("file", send.call_args.kwargs)
        self.assertEqual(len(posted), 2)
        with patch("world_supplies.secrets.choice", return_value="local_gerard_trace") as draw:
            await ask({"random hunter trace":1, "rupee ticket":1})
            self.assertEqual(posted[-1]["nickname"], "Scout")
            self.assertEqual(posted[-1]["audience"], "player")
            self.assertEqual(posted[-1]["items"], {"local_gerard_trace":1, "local_rupee_coupon":1})
            self.assertIn("100 rupees", send.call_args.args[1])
            self.assertIn("Gerard Traces", send.call_args.args[1])
            event.response.edit_message = AsyncMock()
            await send.call_args.kwargs["view"].children[0].callback(event)
            self.assertEqual(posted[-1], dict(posted[-2], confirm="proof"))
            draw.assert_called_once()
            self.assertCountEqual(draw.call_args.args[0], ["local_gerard_trace", "local_library_trace_001"])

            self.assertEqual(matcher.await_count, 2)
            self.assertEqual(matcher.await_args.args[0], ["random hunter trace", "rupee ticket"])

    async def test_supply_catalog_model(self):
        from world_supplies import interpret_items, match_catalog
        names = {"G1":"Golden Box", "B1":"Blue Box"}
        async def match(labels, catalog):
            return match_catalog(labels, catalog, "fake", "medium")

        with patch("model_client._send_response") as api:
            def reply(values):
                api.return_value = {"output":[{"type":"message", "content":[
                    {"type":"output_text", "text":json.dumps({"matches":values})}]}], "usage":{}}
            reply(["G1", "B1"])
            self.assertEqual(await interpret_items({"gold coloured box":4, "blue one":2}, names, match),
                             {"G1":4, "B1":2})
            request = api.call_args.args[0]
            self.assertEqual(request["reasoning"]["effort"], "medium")
            self.assertFalse(request["store"])
            self.assertNotIn("tools", request)
            self.assertIn("Golden Box", request["input"][1]["content"])
            self.assertIn("gold coloured box", request["input"][1]["content"])
            for invalid in ([], ["G1","B1"], [""], ["unknown"], ["FMD1"], [1]):
                reply(invalid)
                with self.assertRaises(ValueError):
                    await interpret_items({"mystery":1}, names, match)
            reply(["B1"])
            self.assertEqual(await interpret_items({"Golden Box":1}, names, match), {"G1":1})
            with self.assertRaises(ValueError):
                await interpret_items({"Blue Box":1}, dict(names, B2="Blue Box"), match)
            api.side_effect = TimeoutError()
            with self.assertRaisesRegex(ValueError, "Nothing was sent"):
                await interpret_items({"mystery":1}, names, match)

    async def test_guild_catalog_match_after_private_review(self):
        from world_supplies import guild_supply_review
        def ok(data):
            return {"status":200, "body":{"data":data}}
        pv = NS(call=AsyncMock(side_effect=[
            ok({"role":"server_owner"}),
            ok([{"server":{"id":4,"owner_discord_id":"1"}}]),
            ok({"items":{"B1":"Blue Box"}}),
            ok({"confirm":"proof", "claim_seconds":604800}),
        ]))
        matcher = AsyncMock(return_value=["B1"])
        proposal = {"world":"4", "audience":"all", "items":{"blue crate":3}}
        _, view = guild_supply_review(1, 2, 3, proposal, pv, matcher=matcher)
        matcher.assert_not_awaited()
        event = NS(user=NS(id=1), guild_id=2, channel_id=3, response=NS(defer=AsyncMock()),
                   followup=NS(send=AsyncMock()))
        await view.children[0].callback(event)
        matcher.assert_awaited_once_with(["blue crate"], {"B1":"Blue Box"})
        self.assertTrue(event.followup.send.call_args.kwargs["ephemeral"])
        self.assertEqual(json.loads(pv.call.await_args.kwargs["body"])["items"], {"B1":3})

    def test_supply_item_aliases(self):
        from world_supplies import resolve_items
        names = {"local_gerard_trace":"Gerard Traces", "local_sylvester_trace":"Sylvester Traces",
                 "a":"Fuel Coupon", "b":"Letters Coupon"}
        request = {}
        resolve_items(request, {"random hunter traces":3, "Gerard trace":1,
                                "fuel tickets":2, "fight club ticket":1}, names)
        self.assertEqual(request["items"], {"local_sylvester_trace":3, "local_gerard_trace":1, "a":2, "b":1})
        with self.assertRaises(ValueError):
            resolve_items({}, {"random hunter trace":1}, {"x":"Trace Magnifier"})
        with self.assertRaises(ValueError):
            resolve_items({}, {"fuel ticket":1}, dict(names, c="Fuel Coupon"))
        with self.assertRaises(ValueError):
            resolve_items({}, {"fuel ticket":1, "a":1}, names)

    async def test_all_supplies_claim_deadline(self):
        from world_supplies import SupplyForm
        pv = NS(call=AsyncMock(return_value={"status": 200, "body": {
            "data": {"confirm": "ok", "claim_seconds": 604800}}}))
        send = AsyncMock()
        event = NS(user=NS(id=123), guild_id=None, channel=NS(type=discord.ChannelType.private),
                   response=NS(defer=AsyncMock()))
        form = SupplyForm("123", 4, "Test", "all", pv, send)
        self.assertEqual(len(form.children), 5)
        self.assertFalse(form.end.required)
        form.fuel._value, form.manda._value = "45", "0"
        await form.on_submit(event)
        self.assertNotIn("ends_at", json.loads(pv.call.call_args.kwargs["body"]))
        self.assertIn("7 days of distribution start", send.call_args.args[1])
        form.end._value = "2035-01-01T02:00:00Z"
        await form.on_submit(event)
        request = json.loads(pv.call.call_args.kwargs["body"])
        self.assertNotIn("starts_at", request)
        self.assertIn(f"before <t:{request['ends_at']}:F>", send.call_args.args[1])
        self.assertNotIn("7 days", send.call_args.args[1])
        form.start._value = "2035-01-01T12:00:00+09:00"
        pv.call.reset_mock()
        await form.on_submit(event)
        pv.call.assert_not_awaited()
        form.start._value = "2035-01-01T10:00:00+09:00"
        await form.on_submit(event)
        request = json.loads(pv.call.call_args.kwargs["body"])
        self.assertEqual(request["ends_at"] - request["starts_at"], 3600)

    async def test_login_supply_preview(self):
        from world_supplies import SupplyForm
        pv = NS(call=AsyncMock(return_value={"status": 200, "body": {
            "data": {"confirm": "ok", "claim_seconds": 172800}}}))
        send = AsyncMock()
        event = NS(user=NS(id=123), guild_id=None, channel=NS(type=discord.ChannelType.private),
                   response=NS(defer=AsyncMock()))
        form = SupplyForm("123", 4, "Test", "login", pv, send)
        form.fuel._value = "45"
        form.manda._value = "0"
        form.note._value = "Thank you!"
        form.start._value = "2035-01-01T10:00:00+09:00"
        form.end._value = "2035-01-01T00:00:00Z"
        await form.on_submit(event)
        pv.call.assert_not_awaited()
        form.end._value = "2035-01-01T02:00:00Z"
        await form.on_submit(event)
        request = json.loads(pv.call.call_args.kwargs["body"])
        self.assertEqual(request["message"], "Thank you!")
        self.assertEqual(request["ends_at"] - request["starts_at"], 3600)
        self.assertIn("2 days of first qualifying login", send.call_args.args[1])

    async def test_resource_mail_uses_owner_preview_only(self):
        actions = {}
        pv = NS(call=AsyncMock(side_effect=[
            {"status": 200, "body": {"data": {"role": "server_owner"}}},
            {"status": 200, "body": {"data": [{"server": {"id": 4, "owner_discord_id": "123",
                "localizations": {"en": {"name": "Test"}}}}]}},
            {"status": 200, "body": {"data": {"confirm": "proof", "sender": "Windy", "content": "Hello!"}}}]))
        create_pv_views(discord, pv, actions)
        event = NS(user=NS(id=123), guild_id=None, channel=NS(type=discord.ChannelType.private),
                   response=NS(is_done=lambda: True, defer=AsyncMock()), followup=NS(send=AsyncMock()))
        await actions["send-mail"](event, "send-mail", "4", {"audience":"all","content":"Hello!"}, chat=True)
        self.assertEqual(pv.call.await_args.args, ("POST", "/players/me/world-mail"))
        self.assertNotIn("confirm", json.loads(pv.call.await_args.kwargs["body"]))
        self.assertIn("view", event.followup.send.await_args.kwargs)

    async def test_revised_mail_invalidates_old_confirmation(self):
        from resource_tools import DeliveryDraft, MAIL
        from world_supplies import preview_chat_supply
        letter = DeliveryDraft(MAIL)
        letter.update(dict(mode="new", audience="login", world="Test", content="Old",
                           starts_at="2035-01-01T09:00:00+09:00", duration_seconds=3600))
        posted = []

        async def call(method, path, **kwargs):
            if path == "/servers":
                data = [{"server": {"id": 4, "owner_discord_id": "123", "localizations": {"en":{"name":"Test"}}}}]
            else:
                self.assertEqual((method, path), ("POST", "/players/me/world-mail"))
                body = json.loads(kwargs["body"])
                posted.append(body)
                data = ({"state":"submitted", "job_id":"job"} if "confirm" in body else
                        {"confirm":"proof", "sender":"Owner", "content":body["content"]})
            return {"status":200, "body":{"data":data}}

        event = NS(user=NS(id=123), guild_id=None, channel=NS(type=discord.ChannelType.private),
                   response=NS(defer=AsyncMock(), edit_message=AsyncMock()))
        send = AsyncMock()

        async def preview():
            event.delivery_version = (letter, letter.fields)
            fields = dict(letter.fields)
            await preview_chat_supply(event, fields.pop("world"), fields, NS(call=call), send, mail=True)
            return send.await_args.kwargs["view"].children[0]

        old = await preview()
        letter.update(dict(mode="revise", content="Updated"))
        current = await preview()
        await old.callback(event)
        self.assertEqual(len(posted), 2)
        self.assertEqual(letter.fields["content"], "Updated")
        await current.callback(event)
        await current.callback(event)
        self.assertEqual(len(posted), 3)
        self.assertEqual(posted[-1], dict(posted[1], confirm="proof"))
        self.assertEqual(posted[-1]["content"], "Updated")
        self.assertEqual(posted[-1]["ends_at"] - posted[-1]["starts_at"], 3600)
        self.assertIsNone(letter.fields)

    async def test_mail_confirmation(self):
        from world_supplies import MailForm
        pv = NS(call=AsyncMock(side_effect=[
            {"status": 200, "body": {"data": {"confirm": "proof", "sender": "Windy", "content": "Hello!"}}},
            {"status": 200, "body": {"data": {"job_id": "abc", "state": "submitted"}}}]))
        send = AsyncMock()
        event = NS(user=NS(id=123), guild_id=None, channel=NS(type=discord.ChannelType.private),
                   response=NS(defer=AsyncMock(), edit_message=AsyncMock()))
        form = MailForm("123", 4, "Test", "player", pv, send)
        form.nickname._value = "MoonRider"
        form.message._value = "Hello!"
        await form.on_submit(event)
        self.assertEqual(pv.call.await_count, 1)
        self.assertEqual(pv.call.call_args.args[1], "/players/me/world-mail")
        self.assertIn("Windy", send.call_args.kwargs["embed"].title)
        view = send.call_args.kwargs["view"]
        event.user.id = 456
        await view.children[0].callback(event)
        self.assertEqual(pv.call.await_count, 1)
        event.user.id = 123
        await view.children[0].callback(event)
        await view.children[0].callback(event)
        self.assertEqual(pv.call.await_count, 2)
        self.assertEqual(json.loads(pv.call.call_args.kwargs["body"]), dict(
            server_id=4, audience="player", nickname="MoonRider", content="Hello!", confirm="proof"))

    async def test_supply_confirmation(self):
        from world_supplies import SupplyForm
        pv = NS(call=AsyncMock(side_effect=[
            {"status": 200, "body": {"data": {"confirm": "proof", "claim_seconds": 604800}}},
            {"status": 200, "body": {"data": {"job_id": "abc", "state": "submitted"}}}]))
        send = AsyncMock()
        event = NS(user=NS(id=123), guild_id=None, channel=NS(type=discord.ChannelType.private),
                   response=NS(defer=AsyncMock(), edit_message=AsyncMock()))
        form = SupplyForm("123", 4, "Test", "player", pv, send)
        form.nickname._value = "Player One"
        form.manda._value = "20"
        form.fuel._value = "0"
        await form.on_submit(event)
        self.assertEqual(pv.call.await_count, 1)
        view = send.call_args.kwargs["view"]
        event.user.id = 456
        await view.children[0].callback(event)
        self.assertEqual(pv.call.await_count, 1)
        event.user.id = 123
        await view.children[0].callback(event)
        await view.children[0].callback(event)
        self.assertEqual(pv.call.await_count, 2)
        self.assertEqual(json.loads(pv.call.call_args.kwargs["body"]), {
            "server_id": 4, "nickname": "Player One", "audience": "player",
            "confirm": "proof", "free_manda": 20, "fuel": 0})

    async def test_export_is_delivered_after_confirmation_and_notification_defaults_load(self):
        client = discord.Client(intents=discord.Intents.none())
        prefs = {"account_notices": True, "entry_notices": False,
                 "maintenance_reminders": True, "server_ids": [1]}
        game = {"options": [{"id": key, "is_active": 0} for key in (
            "do_not_disturb", "temple_detect", "hot_deal", "time_limit_event", "friend_request",
            "msg_receive", "gvg_register", "gvg_defense", "gvg_offense", "gvg_result")],
            "visited_server_ids": [4], "global_do_not_disturb": False,
            "world_overrides": {"4": [{"id": "hot_deal", "is_active": 1}]}}
        worlds = [{"server": {"owner_discord_id": "456"}}]

        async def call(method, path, **kwargs):
            data = {
                "/players/me/notifications": prefs,
                "/players/me/game-notifications": game,
                "/players/me/requests/request-a/export": {"format":"blustone-zip-v2", "archive_base64":"UEsDBHRlc3Q=", "complete":False},
                "/players/me": {"pvid": 123, "display_name": "Player",
                                "profile_url": "https://example.invalid/profile.png"},
                "/servers": worlds,
            }[path]
            return {"status": 200, "body": {"data": data}}

        pv = NS(call=AsyncMock(side_effect=call), export_hours=12, prepare=Mock(),
                schedule_export_message=Mock(),
                submit=AsyncMock(return_value={"status": 200, "body": {"data": {
                    "id": "request-a", "pv_status": "completed"}}}))
        command = create_pv_views(discord, pv).get("account")
        initial = NS(guild_id=None, channel=NS(type=discord.ChannelType.private), user=NS(id=123),
                     response=NS(is_done=lambda: False, send_message=AsyncMock()))
        await command(initial)
        message = initial.response.send_message.call_args
        self.assertIn("Your Blustone account", message.args[0])
        menu = {child.label: child for child in message.kwargs["view"].children}
        self.assertNotIn("Check nickname", menu)
        self.assertNotIn("Request details", menu)
        self.assertNotIn("My requests", menu)
        click = NS(guild_id=None, channel=initial.channel, user=initial.user,
                   id=111, channel_id=222, filesize_limit=1024,
                   response=NS(is_done=lambda: True, defer=AsyncMock()), followup=NS(send=AsyncMock()))
        click.user.avatar = NS(key="test_avatar")
        await menu["Request export"].callback(click)
        self.assertNotIn('{"kind"', click.followup.send.call_args.args[0])
        confirmation = click.followup.send.call_args.kwargs["view"]
        pv.submit.assert_not_called()
        click.followup.send.return_value = NS(id=333)
        await confirmation.children[0].callback(click)
        delivered = click.followup.send.call_args
        self.assertIn("available here for 12 hours. This message will expire", delivered.args[0])
        self.assertEqual(delivered.kwargs["file"].filename, "Blustone-Export.zip")
        self.assertEqual(delivered.kwargs["file"].fp.read(), bytes.fromhex("504b030474657374"))
        pv.call.assert_awaited_with("GET", "/players/me/requests/request-a/export", actor="123")
        pv.schedule_export_message.assert_called_once()
        self.assertIn("Some services", delivered.args[0])
        click.filesize_limit = 7
        await menu["Request export"].callback(click)
        again = click.followup.send.call_args.kwargs["view"]
        await again.children[0].callback(click)
        fallback = click.followup.send.call_args
        self.assertNotIn("file", fallback.kwargs)
        self.assertIn("request-a", fallback.args[0])
        self.assertIn("My Info", fallback.args[0])
        self.assertEqual(pv.schedule_export_message.call_count, 2)
        click.filesize_limit = 1024
        await menu["Request export"].callback(click)
        confirmation = click.followup.send.call_args.kwargs["view"]
        async def reject_upload(*args, **kwargs):
            if "file" in kwargs:
                raise discord.HTTPException(NS(status=413, reason="Too large"), {"code": 40005})
            return NS(id=334)

        click.followup.send.side_effect = reject_upload
        await confirmation.children[0].callback(click)
        click.followup.send.side_effect = None
        self.assertIn("My Info", click.followup.send.call_args.args[0])
        self.assertEqual(pv.schedule_export_message.call_count, 3)
        await menu["Notifications"].callback(click)
        view = click.followup.send.call_args.kwargs["view"]
        self.assertIn("Account notices · On", [getattr(child, "label", "") for child in view.children])
        self.assertEqual(len(view.children), 4)
        pv.submit.return_value = {"status": 200, "body": {"data": {
            **prefs, "account_notices": False}}}
        click.edit_original_response = AsyncMock()
        await view.children[0].callback(click)
        saved = json.loads(pv.prepare.call_args.args[4])
        self.assertEqual(saved, {**prefs, "account_notices": False})
        self.assertEqual(view.children[0].label, "Account notices · Off")
        click.edit_original_response.assert_awaited_once()
        await view.children[-1].callback(click)
        panel = click.followup.send.call_args.kwargs["view"]
        pv.submit.return_value = {"status": 200, "body": {"data": {**game, "global_do_not_disturb": True}}}
        global_button = next(b for b in panel.children if getattr(b, "label", "") == "Global mute · Off")
        await global_button.callback(click)
        self.assertEqual(json.loads(pv.prepare.call_args.args[4]), {"global_do_not_disturb": True})
        panel = click.edit_original_response.call_args.kwargs["view"]
        picker = next(b for b in panel.children if isinstance(b, discord.ui.Select))
        picker._values = ["4"]
        await picker.callback(click)
        panel = click.edit_original_response.call_args.kwargs["view"]
        self.assertIn("Hot deals · On", [getattr(b, "label", "") for b in panel.children])
        mute = next(b for b in panel.children if getattr(b, "label", "") == "Mute · Off")
        await mute.callback(click)
        self.assertEqual(json.loads(pv.prepare.call_args.args[4]),
                         {"server_id": 4, "options": [{"id": "do_not_disturb", "is_active": 1}]})
        for action in ("Sign out all devices", "Delete account"):
            await menu[action].callback(click)
            self.assertNotIn("json", click.followup.send.call_args.args[0])
            self.assertIn("view", click.followup.send.call_args.kwargs)
            self.assertNotIn("worlds you own", click.followup.send.call_args.args[0])
        worlds.append({"server": {"owner_discord_id": "123"}})
        await menu["Delete account"].callback(click)
        self.assertIn("Your worlds will be unavailable during the wait and anonymized on deletion.", click.followup.send.call_args.args[0])
        confirm_delete = click.followup.send.call_args.kwargs["view"].children[0]
        pv.submit.return_value = {"status": 200, "body": {"data": {"pv_status": "pending"}}}
        await confirm_delete.callback(click)
        self.assertEqual(click.followup.send.call_args.args[0], "Your account deletion is pending.")
        await menu["Delete account"].callback(click)
        pv.submit.return_value = {"status": 200, "body": {"data": {"pv_status": "scheduled", "delete_at": "2030-01-01T00:00:00Z"}}}
        await click.followup.send.call_args.kwargs["view"].children[0].callback(click)
        self.assertIn("Cancel deletion before <t:", click.followup.send.call_args.args[0])
        await menu["Cancel deletion"].callback(click)
        pv.submit.return_value = {"status": 200, "body": {"data": {"cancelled": True}}}
        await click.followup.send.call_args.kwargs["view"].children[0].callback(click)
        self.assertEqual(pv.submit.call_args.args[3], "/players/me/cancel-deletion")
        self.assertIn("Deletion cancelled", click.followup.send.call_args.args[0])
        await menu["Sign out all devices"].callback(click)
        confirm_signout = click.followup.send.call_args.kwargs["view"].children[0]
        await confirm_signout.callback(click)
        self.assertEqual(click.followup.send.call_args.args[0], "You’ve been signed out on all devices.")
        await menu["Sync Photo"].callback(click)
        self.assertEqual(click.followup.send.call_args.args[0], "Your Blustone profile photo is synced.")
        self.assertNotIn("view", click.followup.send.call_args.kwargs)
        self.assertEqual(json.loads(pv.submit.call_args.args[4]), {"avatar_hash": "test_avatar"})
        await menu["My profile"].callback(click)
        profile = click.followup.send.call_args.kwargs["embed"]
        self.assertEqual(profile.thumbnail.url, "https://example.invalid/profile.png")
        self.assertIn("Player ID (PVID)** · 123", profile.description)
        pv.call.side_effect = None
        pv.call.return_value = {"status": 404, "body": {}}
        await menu["My profile"].callback(click)
        self.assertEqual(click.followup.send.call_args.args[0],
                         "There’s no Blustone account linked to this Discord account yet. "
                         "Choose **How to link Discord** in the account panel to get started.")
        await client.close()

    async def test_administrators_resolve_only_after_authorization_and_role_menu_has_three_choices(self):
        client = discord.Client(intents=discord.Intents.none())
        user_id = "123456789123456789"
        permissions = {"role": "none"}
        administrators = {"status": 403, "body": {"error": "forbidden"}}

        async def call(method, path, **kwargs):
            if path == "/me":
                return {"status": 200, "body": {"data": permissions}}
            return administrators

        pv = NS(call=AsyncMock(side_effect=call))
        tree = create_pv_views(discord, pv)
        command = tree.get("platform")
        fetch = AsyncMock(return_value=NS(display_name="Support Admin", name="support_admin"))
        interaction = NS(guild_id=None, channel=NS(type=discord.ChannelType.private), user=NS(id=123),
                         response=NS(is_done=lambda: False, send_message=AsyncMock(), defer=AsyncMock(),
                                     send_modal=AsyncMock()), client=NS(fetch_user=fetch))
        await command(interaction)
        self.assertIn("Only Blustone server owners and PV owners",
                      interaction.response.send_message.call_args.args[0])
        self.assertNotIn("view", interaction.response.send_message.call_args.kwargs)
        permissions["role"] = "server_owner"
        await command(interaction)
        buttons = {child.label: child for child in interaction.response.send_message.call_args.kwargs["view"].children}
        self.assertNotIn("Retry an uncertain operation", buttons)
        await buttons["List administrators"].callback(interaction)
        fetch.assert_not_called()
        administrators.update(status=200, body={"data": {user_id: "pv_owner"}})
        permissions["role"] = "none"
        await buttons["List administrators"].callback(interaction)
        fetch.assert_not_called()
        permissions["role"] = "pv_owner"
        await buttons["List administrators"].callback(interaction)
        fetch.assert_awaited_once_with(int(user_id))
        self.assertIn(r"Support Admin** (@support\_admin) · PV Owner", interaction.response.send_message.call_args.args[0])
        await buttons["Change a role"].callback(interaction)
        role = interaction.response.send_modal.call_args.args[0].children[1]
        self.assertEqual([option.value for option in role.component.options], ["none", "server_owner", "pv_owner"])
        self.assertIn("Player removes", role.description)
        await client.close()

    def test_nickname_rules_are_explained(self):
        reserved = {"status": 422, "body": {"error": {"code": "nickname_reserved"}}}
        self.assertIn("square brackets", error_message(reserved))
        for code in ("nickname_space", "nickname_length"):
            response = {"status": 422, "body": {"error": {"code": code}}}
            self.assertIn("2 to 12 characters and no spaces", error_message(response))

    def test_country_limit_in_guilds_and_direct_messages(self):
        with patch("discord_service.respond", return_value=("Reply", {})) as model:
            for private in (True, False):
                natara_reply("How often can I change my flag?", "Unknown", direct_message=private,
                             operating_characters=[], key="test")
                rules = model.call_args.args[0]["input"][0]["content"][0]["text"]["profile_country"]
                self.assertIn("first country from the neutral flag", rules)
                self.assertIn("once per account across all worlds", rules)
                self.assertIn("My Info → Account Information", rules)

    def test_nickname_knowledge_in_guilds_and_direct_messages(self):
        with patch("discord_service.respond", return_value=("Reply", {})) as model:
            for private in (True, False):
                natara_reply("What are the player name rules?", "Unknown", direct_message=private,
                             operating_characters=[], key="test")
                prompt = model.call_args.args[0]["input"][0]["content"][0]["text"]
                rules = prompt["player_name_rules"]
                self.assertIn("2 to 12", rules["format"])
                self.assertIn("No whitespace", rules["format"])
                self.assertIn("all worlds", rules["uniqueness"])
                self.assertIn('"existing names"', rules["wording"])
                self.assertIn("can stay", rules["existing_names"])
                self.assertIn("Reserved names", rules["moderation"])
                self.assertIn("Unicode", rules["moderation"])
                self.assertIn("anywhere", rules["moderation"])
                for tag in ("[DEV]", "[ADMIN]", "[MOD]", "[GM]"):
                    self.assertIn(tag, rules["moderation"])

    def test_nickname_tool_only_available_in_direct_messages(self):
        with patch("discord_service.respond", return_value=("Reply", {})) as model:
            for private in (True, False):
                natara_reply("Change my nickname to MoonRider", "Unknown", direct_message=private,
                             operating_characters=[], key="test", nickname_check=lambda args: "")
                self.assertEqual("functions" in model.call_args.kwargs, private)

    async def test_rename_preserves_translations_and_verifies_via_get(self):
        from pv_commands import WorldAccess
        client = discord.Client(intents=discord.Intents.none())
        self.addAsyncCleanup(client.close)
        server = dict(id=2, owner_discord_id="123", localizations={
            "en": {"name": "Test", "description": "Old"}, "ja": {"name": "Test JP", "description": "Other"}})
        events = []

        async def call(method, path, actor):
            events.append((method, path))
            data = {"/me": {"role": "server_owner"}, "/servers": [{"server": server}],
                    "/servers/2": {"server": server}}
            data["/resources"] = [dict(type="world", id="2", permission="owner",
                                       names={k:v["name"] for k,v in server["localizations"].items()})]
            return {"status": 200, "etag": '"8"', "body": {"data": data[path]}}

        async def submit(key, actor, method, path, body, revision):
            events.append((method, path))
            self.assertEqual((actor, revision), ("123", "8"))
            server.update(json.loads(body))
            return {"status": 200, "body": {}}

        pv = NS(call=call, prepare=Mock(), submit=AsyncMock(side_effect=submit))
        access = WorldAccess(pv, "123")
        await access.read("")
        actions = {}
        create_pv_views(discord, pv, actions)
        ctx = NS(guild_id=None, channel=NS(type=discord.ChannelType.private), id=456, user=NS(id=123),
                 response=NS(is_done=lambda: True, defer=AsyncMock()), followup=NS(send=AsyncMock()),
                 world_reads=access.reads)
        changes = {"localizations": {"en": {"name": "Snowfall"}}}
        await actions["edit"](ctx, "edit", "2", json.dumps(changes), chat=True)
        preview = ctx.followup.send.call_args
        self.assertIn("Test → Snowfall", preview.args[0])
        pv.submit.assert_not_awaited()
        await preview.kwargs["view"].children[0].callback(ctx)
        self.assertEqual(events[-2:], [("PATCH", "/servers/2"), ("GET", "/servers/2")])
        self.assertIn("updated and verified", ctx.followup.send.call_args.args[0])
        self.assertEqual(server["localizations"]["en"], {"name": "Snowfall", "description": "Old"})
        self.assertEqual(server["localizations"]["ja"]["name"], "Test JP")

    async def test_world_patch_requires_fresh_snapshot_and_one_owner_confirmation(self):
        client = discord.Client(intents=discord.Intents.none())
        self.addAsyncCleanup(client.close)
        role = {"status": 200, "body": {"data": {"role": "pv_owner"}}}
        registry = {"status": 200, "etag": '"8"', "body": {"data": []}}
        pv = NS(call=AsyncMock(side_effect=lambda method, path, **kw: role if path == "/me" else registry),
                prepare=Mock(), submit=AsyncMock(return_value={"status": 200, "body": {}}))
        actions = {}
        create_pv_views(discord, pv, actions)
        ctx = NS(guild_id=None, channel=NS(type=discord.ChannelType.private), id=456, user=NS(id=123),
                 response=NS(is_done=lambda: True, defer=AsyncMock()), followup=NS(send=AsyncMock()),
                 world_reads={}, reason_about_failure=AsyncMock())
        changes = dict(localizations={"en": {"description": "Welcome"}}, supports_reset=True,
                       web_links={"customer_service": "https://example.org/help"})
        settings = dict(localizations={"en": {"name": "Test", "description": "Old"},
                                       "ja": {"name": "Test", "description": "A"*1500}})
        async def edit():
            await actions["edit"](ctx, "edit", "2", json.dumps(changes), chat=True)
            return ctx.followup.send.call_args
        self.assertIn("first", (await edit()).args[0])
        ctx.world_reads["2"] = ("7", settings)
        self.assertIn("changed", (await edit()).args[0])
        ctx.world_reads["2"] = ("8", settings)
        preview = await edit()
        self.assertIn("Welcome", preview.args[0])
        pv.prepare.assert_not_called()
        pv.submit.assert_not_awaited()
        confirm = preview.kwargs["view"].children[0]
        await confirm.callback(ctx)
        await confirm.callback(ctx)
        pv.submit.assert_awaited_once()
        key, actor, method, path, body, revision = pv.submit.call_args.args
        self.assertEqual((actor, method, path, revision), ("123", "PATCH", "/servers/2", "8"))
        applied = json.loads(body)
        self.assertEqual(applied["localizations"]["ja"], settings["localizations"]["ja"])
        self.assertEqual(applied["localizations"]["en"], {"name": "Test", "description": "Welcome"})
        self.assertEqual(applied["web_links"], changes["web_links"])
        self.assertTrue(applied["supports_reset"])
        ctx.reason_about_failure.assert_awaited_once_with(
            {"operation": "edit", "http_status": 200, "readback": "unavailable"})
        self.assertEqual(pv.call.await_args.args[:2], ("GET", "/servers/2"))

    async def test_chat_actions_check_roles_and_confirm_before_writing(self):
        client = discord.Client(intents=discord.Intents.none())
        role = "none"

        async def call(method, path, **kwargs):
            if path == "/me":
                return {"status": 200, "body": {"data": {"role": role}}}
            if path == "/servers/2":
                return {"status": 403, "body": {}}
            return {"status": 200, "etag": '"7"', "body": {"data": []}}

        pv = NS(call=AsyncMock(side_effect=call), prepare=Mock(),
                submit=AsyncMock(return_value={"status": 200, "body": {}}))
        actions = {}
        create_pv_views(discord, pv, actions)
        self.assertEqual({op for _, op, _ in BINDINGS.values()},
                         (set(actions) - {"nickname-set", "list", "resources", "settings"}) | {"panel"})
        interaction = NS(guild_id=None, channel=NS(type=discord.ChannelType.private), id=456, user=NS(id=123),
                         response=NS(is_done=lambda: True, defer=AsyncMock()), followup=NS(send=AsyncMock()))
        await actions["freeze"](interaction, "freeze", "789", '{"frozen":true}', chat=True)
        self.assertIn("Only PV owners", interaction.followup.send.call_args.args[0])
        role = "server_owner"
        await actions["disabled"](interaction, "disabled", "2", '{"disabled":true}', chat=True)
        self.assertIn("permission", interaction.followup.send.call_args.args[0])
        pv.prepare.assert_not_called()
        role = "pv_owner"
        await actions["freeze"](interaction, "freeze", "789", '{"frozen":true}', chat=True)
        confirm = interaction.followup.send.call_args.kwargs["view"].children[0]
        pv.prepare.assert_not_called()
        role = "server_owner"
        await confirm.callback(interaction)
        pv.prepare.assert_not_called()
        role = "pv_owner"
        await actions["freeze"](interaction, "freeze", "789", '{"frozen":true}', chat=True)
        await interaction.followup.send.call_args.kwargs["view"].children[0].callback(interaction)
        pv.submit.assert_awaited_once_with("discord_456", "123", "PUT", "/players/789/freeze", b'{"frozen":true}', None)
        await client.close()

    def test_management_skill_is_only_available_in_direct_messages(self):
        with patch("discord_service.respond", return_value=("Reply", {})) as model:
            for private in (True, False):
                natara_reply("Show my profile", "Unknown", direct_message=private,
                             operating_characters=[], key="test", private_tools=((DISCOVER, Mock()),))
                self.assertEqual("functions" in model.call_args.kwargs, private)
