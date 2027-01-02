import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from discord_service import natara_reply
from player_feedback import PlayerFeedback, classify_feedback, public_feedback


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
            self.assertEqual(store.close(item["rowid"], item["recorded_at"]), "deleted")
            self.assertEqual(store.close(item["rowid"], item["recorded_at"]), "not_found")
            self.assertIsNone(store.random_item())
            store.save([("later", *rows[0][1:])])
            self.assertEqual(store.close(item["rowid"], item["recorded_at"]), "not_found")
            self.assertEqual(store.random_item()["recorded_at"], "later")

    def test_review_tool_requires_verified_developer_in_dm_or_guild(self):
        with patch("discord_service.respond", return_value=("Reply", {})) as model:
            for developer, dm in ((False, True), (False, False), (True, False), (True, True)):
                natara_reply("Review player feedback", "Unknown", direct_message=dm, operating_characters=[],
                             key="key", speaking_to_developer=developer, feedback_lookup=lambda: None,
                             current_feedback={"rowid": 1, "recorded_at": "now", "original_text": "An earlier item."},
                             feedback_close=lambda rowid, recorded_at: "deleted")
                self.assertEqual("functions" in model.call_args.kwargs, developer)
                context = model.call_args.args[0]["input"][1]["content"]
                self.assertEqual("current_player_feedback" in context, developer)
                if developer:
                    self.assertNotIn("rowid", context["current_player_feedback"])
                    tools = dict((definition["name"], handler)
                                 for definition, handler in model.call_args.kwargs["functions"])
                    self.assertIn("feedback_outcome: deleted", tools["close_player_feedback"]({}))

    def test_public_review_and_followup_exclude_private_fields(self):
        item = {"rowid": 1, "recorded_at": "now", "state": "open", "category": "complaint", "emotion": "angry",
                "display_name": "Private Name", "original_text": "A uniquely identifying complaint"}
        with patch("player_feedback.respond", return_value=('{"topic":"chat"}', {})):
            public_item = public_feedback(item, "key")
        self.assertEqual(public_item, {"rowid": 1, "recorded_at": "now", "state": "open", "category": "complaint", "emotion": "angry",
                                       "public_topic": "chat"})

        def reply(request, key, *, functions, tool_limits):
            context = request["input"][1]["content"]
            review = next(handler for definition, handler in functions if definition["name"] == "review_player_feedback")
            tool_result = review({})
            self.assertIn(item["emotion"], tool_result)
            for value in (item["display_name"], item["original_text"]):
                if dm:
                    self.assertIn(value, tool_result)
                else:
                    self.assertNotIn(value, tool_result)
                    self.assertNotIn(value, str(context["current_player_feedback"]))
            return "A model response that mentions Private Name.", {}

        with patch("discord_service.respond", side_effect=reply):
            for dm in (False, True):
                result = natara_reply("Review feedback", "Unknown", direct_message=dm, operating_characters=[],
                                      speaking_to_developer=True, key="key",
                                      feedback_lookup=lambda: item if dm else public_item,
                                      current_feedback=item)
                if not dm:
                    self.assertEqual(result, "A player raised a concern about the chat bot experience. They seemed angry.")
