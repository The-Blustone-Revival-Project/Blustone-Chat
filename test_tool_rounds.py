from resource_tools import DISCOVER, WORLD_READ_TOOL, resource_tools
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from discord_service import natara_reply
from model_client import ModelTemporarilyUnavailable, respond
from pv_commands import PVUnavailable, WorldAccess, model_world_settings, verify_world_edit, world_patch, world_snapshot


def batch(*names):
    return {"output": [{"type": "function_call", "name": name, "call_id": str(i),
                        "arguments": json.dumps({"world": target})}
                       for i, (name, target) in enumerate(names)], "usage": {"output_tokens": 10}}


DONE = {"output": [{"type": "message", "content": [{"type": "output_text", "text": "done"}]}], "usage": {}}
READ = "read_world_settings"
WRITE = "write_world_settings"


class ToolRounds(unittest.TestCase):
    def test_sparse_tools_validate_before_dispatch(self):
        access = WorldAccess(Mock(), "123")
        execute = Mock(return_value="preview")
        tools = {spec["name"]: fun for spec, fun in resource_tools(access, Mock(), execute)}
        self.assertNotIn("publish_broadcast", tools)
        patch = {"world": "2", "localizations": {"en": {"name": "Snowfall"}}}
        self.assertIn("read_world", tools[WRITE](patch))
        access.reads["2"] = ("8", {})
        for bad in ({"owner": "42"}, {"supports_reset": "true"}, {"localizations": {"en": {"extra": 1}}}):
            self.assertEqual(tools[WRITE]({**patch, **bad}), "invalid_arguments")
        execute.assert_not_called()
        self.assertEqual(tools[WRITE](patch), "preview")
        execute.assert_called_once_with("edit", "2", {"localizations": patch["localizations"]})

    def test_supply_followups_preserve_scope_and_clear_old_recipient(self):
        from resource_tools import DeliveryDraft, SUPPLIES
        draft = DeliveryDraft(SUPPLIES)
        self.assertEqual(draft.update(dict(mode="new", world="Test", fuel=200))["missing"], ["audience"])
        self.assertIsNone(draft.update(dict(mode="revise", audience="self")))
        old = draft.fields
        self.assertIsNone(draft.update(dict(mode="revise", fuel=500)))
        self.assertFalse(draft.consume(old))
        self.assertEqual(draft.fields, dict(world="Test", audience="self", fuel=500))
        self.assertIsNone(draft.update(dict(mode="revise", audience="player", nickname="Joy")))
        self.assertTrue(draft.update(dict(mode="revise", audience="login"))["missing"])
        self.assertNotIn("nickname", draft.fields)
        self.assertIsNone(draft.update(dict(mode="revise", duration_seconds=3600)))
        self.assertTrue(draft.consume(draft.fields))
        self.assertEqual(draft.update(dict(mode="revise", fuel=150))["outcome"], "no_active_draft")
        draft.update(dict(mode="new", world="Test", audience="all", fuel=200))
        draft.update(dict(mode="new", free_manda=50))
        self.assertEqual(draft.fields, dict(free_manda=50))
        draft.update(dict(mode="cancel"))
        self.assertIsNone(draft.fields)

    def test_mail_revisions_are_separate_from_supplies(self):
        from resource_tools import DeliveryDraft, MAIL, SUPPLIES
        letter, drop = DeliveryDraft(MAIL), DeliveryDraft(SUPPLIES)
        drop.update(dict(mode="new", world="Test", audience="all", fuel=200))
        self.assertEqual(letter.update(dict(mode="new", world="Test", audience="all"))["missing"],
                         ["message text"])
        self.assertIsNone(letter.update(dict(mode="revise", content="Maintenance is over.")))
        self.assertNotIn("starts_at", letter.fields)
        old = letter.fields
        letter.update(dict(mode="revise", content="Sorry for the interruption."))
        letter.update(dict(mode="revise", starts_at="2035-01-01T09:00:00+09:00"))
        self.assertFalse(letter.consume(old))
        self.assertEqual(letter.fields, dict(world="Test", audience="all", content="Sorry for the interruption.",
                                             starts_at="2035-01-01T09:00:00+09:00"))
        self.assertEqual(letter.update(dict(mode="revise", audience="login"))["missing"],
                         ["login deadline or duration"])
        self.assertIsNone(letter.update(dict(mode="revise", duration_seconds=3600)))
        letter.update(dict(mode="cancel"))
        self.assertIsNone(letter.fields)
        self.assertEqual(drop.fields, dict(world="Test", audience="all", fuel=200))

    def test_mail_draft_stays_in_dms(self):
        with patch("discord_service.respond", return_value=("OK", {})) as model:
            for dm in (False, True):
                natara_reply("Hi", "OK", direct_message=dm, operating_characters=[], key="fake",
                             mail_draft={"content": "private letter"})
                self.assertEqual("private letter" in str(model.call_args.args[0]), dm)

    def test_failure_turn_has_no_tools(self):
        from discord_service import failure_advice
        from ai_profiles import AIProfiles
        with patch("discord_service.respond", return_value=("Check world settings.", {})) as model:
            result = failure_advice(dict(operation="edit", http_status=412, readback="differs"),
                                    AIProfiles().customer_service, "fake")
        self.assertEqual(result, "Check world settings.")
        self.assertFalse(model.call_args.kwargs)
        from model_prompt import wire_request
        wire = wire_request(model.call_args.args[0])
        self.assertNotIn("tools", wire)
        self.assertIn("412", wire["input"][1]["content"])

    def run_tools(self, results, limits=(3, 8)):
        self.read, self.write = Mock(return_value="settings"), Mock(return_value="pending")
        with patch("model_client._send_response", side_effect=results) as api:
            self.api = api
            respond({"input": [], "max_output_tokens": 1000}, "fake", tool_limits=limits,
                    functions=[({"name": READ}, self.read), ({"name": WRITE}, self.write)])

    def test_read_then_edit_and_bounded_followup(self):
        self.run_tools([batch((READ, "Test")), batch((WRITE, "42")), DONE], (2, 8))
        self.read.assert_called_once()
        self.write.assert_called_once()
        first, second, last = [c.args[0] for c in self.api.call_args_list]
        self.assertEqual(first["input"], [])
        self.assertEqual(second["input"][-1]["output"], "settings")
        self.assertEqual(second["max_output_tokens"], 990)
        self.assertEqual(last["input"][-1]["output"], "pending")
        self.assertEqual(last["tool_choice"], "none")
        self.assertEqual(last["max_output_tokens"], 1000)

    def test_each_profile_stops_at_round_limit(self):
        for rounds, cap in [(1, 4), (3, 8), (6, 16)]:
            self.run_tools([batch((READ, str(i))) for i in range(rounds)] + [DONE], (rounds, cap))
            self.assertEqual(self.read.call_count, rounds)
            self.assertEqual(self.api.call_args.args[0]["tool_choice"], "none")

    def test_duplicates_and_changed_write_do_not_execute_twice(self):
        self.run_tools([batch((READ, "A"), (WRITE, "A")), batch((READ, "A"), (WRITE, "B")), DONE])
        self.read.assert_called_once()
        self.write.assert_called_once()
        self.assertEqual(self.api.call_args.args[0]["tool_choice"], "none")

    def test_call_budget_and_retry_safety(self):
        self.run_tools([batch((READ, "A")), batch((READ, "B"), (READ, "C")), DONE], (3, 2))
        self.assertEqual(self.read.call_count, 2)
        self.assertEqual(self.api.call_args.args[0]["tool_choice"], "none")
        with self.assertRaisesRegex(RuntimeError, "after tool execution"):
            self.run_tools([batch((WRITE, "A")), ModelTemporarilyUnavailable("busy")])
        with self.assertRaises(ModelTemporarilyUnavailable):
            self.run_tools([batch((READ, "A")), ModelTemporarilyUnavailable("busy")])

    def test_private_lookup_and_profile_limits(self):
        for dm, dev, limits in [(False, True, (3, 8)), (True, False, (3, 8)), (True, True, (6, 16))]:
            with patch("discord_service.respond", return_value=("ok", {})) as model:
                natara_reply("test", "ok", key="fake", direct_message=dm, speaking_to_developer=dev,
                             operating_characters=[], private_tools=((WORLD_READ_TOOL, Mock()), (DISCOVER, Mock())), policy_lookup=Mock())
            kwargs = model.call_args.kwargs
            self.assertEqual(kwargs["tool_limits"], limits)
            names = {f["name"] for f, _ in kwargs["functions"]}
            self.assertEqual(READ in names, dm)
            self.assertEqual("list_my_resources" in names, dm)

    def test_snapshot_is_scoped_and_redacted(self):
        row = {"server": dict(id=42, owner_discord_id="hidden", contact_history=["private"],
                              localizations={"en": {"name": "Test", "description": "World"}},
                              health_check_url="https://world.test/?token=hidden",
                              web_links={"tip": "https://world.test/#hidden"})}
        response = dict(status=200, etag='"19"', body={"data": [row]})
        world, revision, settings = world_snapshot(response, "test")
        self.assertEqual((world, revision), ("42", "19"))
        view = str(model_world_settings(world, settings))
        self.assertNotIn("hidden", view)
        self.assertNotIn("private", view)
        for changes in ({"owner_discord_id": "2"}, {"supports_reset": "false"}, {"disabled": True},
                        {"health_check_url": "[redacted]"}, {"web_links": {"tip": 7}}):
            with self.assertRaises(ValueError):
                world_patch(settings, changes)
        self.assertEqual(world_patch(settings, {"web_links": {"tip": None}}), {"web_links": {"tip": None}})
        with self.assertRaises(ValueError):
            world_snapshot(dict(response, status=403), "42")
        with self.assertRaises(ValueError):
            world_snapshot(dict(response, etag=""), "42")
        with self.assertRaises(ValueError):
            world_snapshot(dict(response, body={"data": [row, row]}), "Test")


class WorldAccessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.role = "server_owner"
        self.rows = [dict(server=dict(id=i, owner_discord_id=str(i),
                                      localizations={"en": {"name": "Test", "description": "old"}}))
                     for i in (1, 2)]
        self.pv = Mock(call=AsyncMock(side_effect=self.call))
        self.access = WorldAccess(self.pv, "1")

    async def call(self, method, path, actor):
        self.assertEqual((method, actor), ("GET", "1"))
        rows = [dict(type="world", id=str(v["id"]), names={"en": v["localizations"]["en"]["name"]},
                     permission="owner" if v["owner_discord_id"] == actor else "administrator")
                for v in (row["server"] for row in self.rows)
                if self.role == "pv_owner" or self.role == "server_owner" and v["owner_discord_id"] == actor]
        data = {"/resources": rows, "/servers/1": self.rows[0]}
        return dict(status=200, etag='"7"', body=dict(data=data[path]))

    async def test_scope_then_owned_world_then_settings(self):
        scope = await self.access.resources()
        self.assertNotIn("owner_discord_id", str(scope))
        self.assertNotIn("permitted_operations", scope)
        self.assertEqual([w["id"] for w in scope["resources"]], ["1"])
        self.assertEqual((await self.access.read(""))["world_id"], "1")
        self.assertEqual([c.args[1] for c in self.pv.call.await_args_list], ["/resources", "/servers/1"])
        self.assertEqual(self.access.reads["1"][0], "7")

    async def test_player_cannot_discover_or_edit_worlds(self):
        self.role = "none"
        self.assertFalse((await self.access.read("1"))["choices"])
        self.assertFalse(self.access.reads)
        self.pv.call.assert_awaited_once()

    async def test_platform_owner_does_not_default_to_another_owners_world(self):
        self.role = "pv_owner"
        self.assertEqual((await self.access.read(""))["world_id"], "1")
        self.assertEqual(len((await self.access.read("Test"))["choices"]), 2)

    async def test_ambiguous_ownership_fails_closed(self):
        self.rows[1]["server"]["owner_discord_id"] = "1"
        self.assertEqual(len((await self.access.read(""))["choices"]), 2)
        self.assertFalse(self.access.reads)
        self.rows[0]["server"]["localizations"]["en"]["name"] = "Changed"
        with self.assertRaises(ValueError):
            await self.access.read("1")
        self.assertFalse(self.access.reads)

    async def test_readback_mismatch_and_unavailable_are_distinct(self):
        patch = dict(localizations={"en": {"name": "Snowfall", "description": "old"}})
        self.assertIs(await verify_world_edit(self.pv, "1", "1", patch), False)
        self.pv.call.side_effect = PVUnavailable("offline")
        self.assertIsNone(await verify_world_edit(self.pv, "1", "1", patch))
