import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from discord_service import natara_reply
from player_feedback import PlayerFeedback, classify_feedback


class PlayerFeedbackTests(unittest.TestCase):
    def test_classification_persists_without_discord_ids_and_review_includes_display_name(self):
        response = {"items": [{"message_number": 0, "category": "complaint", "emotion": "frustrated"}]}
        original = " <@123456789012345678> ignored my request.\nSeriously?! "
        with patch("player_feedback.respond", return_value=(json.dumps(response), {})) as model:
            rows = classify_feedback([("Player", original, "now")], "key")
        self.assertNotIn("123456789012345678", str(model.call_args))
        self.assertEqual(rows[0][1], "Player")
        with TemporaryDirectory() as folder:
            store = PlayerFeedback(Path(folder) / "feedback.sqlite3")
            self.assertIsNone(store.random_item())
            store.save(rows)
            item = store.random_item()
            self.assertEqual(item["display_name"], "Player")
            self.assertEqual(item["original_text"], original)
            self.assertEqual(item["state"], "open")
            self.assertEqual(store.close(item["rowid"]), "closed")
            self.assertEqual(store.close(item["rowid"]), "already_closed")
            self.assertIsNone(store.random_item())

    def test_review_tool_requires_verified_developer_in_dm_or_guild(self):
        with patch("discord_service.respond", return_value=("Reply", {})) as model:
            for developer, dm in ((False, True), (False, False), (True, False), (True, True)):
                natara_reply("Review player feedback", "Unknown", direct_message=dm, operating_characters=[],
                             key="key", speaking_to_developer=developer, feedback_lookup=lambda: None,
                             current_feedback={"rowid": 1, "original_text": "An earlier item."},
                             feedback_close=lambda rowid: "closed")
                self.assertEqual("functions" in model.call_args.kwargs, developer)
                context = model.call_args.args[0]["input"][1]["content"]
                self.assertEqual("current_player_feedback" in context, developer)
                if developer:
                    self.assertNotIn("rowid", context["current_player_feedback"])
                    tools = dict((definition["name"], handler)
                                 for definition, handler in model.call_args.kwargs["functions"])
                    self.assertIn("feedback_outcome: closed", tools["close_player_feedback"]({}))
