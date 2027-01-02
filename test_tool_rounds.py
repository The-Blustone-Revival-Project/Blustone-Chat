import json
import unittest
from unittest.mock import Mock, patch

from discord_service import natara_reply
from model_client import ModelTemporarilyUnavailable, respond
from pv_commands import model_world_settings, world_patch, world_snapshot


def batch(*names):
    return {"output": [{"type": "function_call", "name": name, "call_id": str(i),
                        "arguments": json.dumps({"world": target})}
                       for i, (name, target) in enumerate(names)], "usage": {"output_tokens": 10}}


DONE = {"output": [{"type": "message", "content": [{"type": "output_text", "text": "done"}]}], "usage": {}}
READ = "read_world_settings"
WRITE = "manage_blustone"


class ToolRounds(unittest.TestCase):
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
                             operating_characters=[], world_read=Mock(), policy_lookup=Mock())
            kwargs = model.call_args.kwargs
            self.assertEqual(kwargs["tool_limits"], limits)
            self.assertEqual(READ in {f["name"] for f, _ in kwargs["functions"]}, dm)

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
