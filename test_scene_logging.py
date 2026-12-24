from functools import partial
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from model_client import respond
from scene_logging import SceneLog, delete_expired_scene_logs, scene_log_retention
from scene_service import IDLE_SECONDS, Incoming, SceneService


def records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class SceneLoggingTests(unittest.IsolatedAsyncioTestCase):
    def test_retention_removes_expired_streams_and_preserves_recent_or_unmanaged_files(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            now = int(time.time())
            day = 86400
            policy = scene_log_retention({"production": 7})

            def make_scene(deployment, prompt_age, reply_age=None, request_age=None):
                scene = SceneLog(root, deployment, "discord")
                scene.prompt(100, "Player", "C001", "Prompt")
                prompt = scene.folder / "user-prompts.jsonl"
                os.utime(prompt, (now - prompt_age, now - prompt_age))
                if reply_age is not None:
                    scene.reply(100, "C001", "Lantern", "Reply")
                    reply = scene.folder / "agent-replies.jsonl"
                    os.utime(reply, (now - reply_age, now - reply_age))
                if request_age is not None:
                    scene.model_request(100, "C001", {"input": []})
                    request = scene.folder / "model-requests.jsonl"
                    os.utime(request, (now - request_age, now - request_age))
                return scene.folder

            expired = make_scene("production", 8 * day, 7 * day, 8 * day)
            other = expired / "notes.txt"
            other.write_text("Keep these notes.", encoding="utf-8")
            recent_request = make_scene("production", 10 * day, 9 * day, day)
            longer_retention = make_scene("production", 6 * day)
            expired_production = make_scene("production", 31 * day)
            unrelated = expired.parent / "manual-export"
            unrelated.mkdir()
            (unrelated / "user-prompts.jsonl").write_text("Keep this export.", encoding="utf-8")
            os.utime(unrelated / "user-prompts.jsonl", (now - 60 * day, now - 60 * day))

            self.assertEqual(delete_expired_scene_logs(root, policy, now=now), 2)
            self.assertEqual(list(expired.iterdir()), [other])
            self.assertFalse(expired_production.exists())
            self.assertTrue((unrelated / "user-prompts.jsonl").exists())
            self.assertTrue((recent_request / "user-prompts.jsonl").exists())
            self.assertTrue((recent_request / "agent-replies.jsonl").exists())
            self.assertTrue((recent_request / "model-requests.jsonl").exists())
            self.assertTrue((longer_retention / "user-prompts.jsonl").exists())
            self.assertEqual(delete_expired_scene_logs(
                root, scene_log_retention({"production": None}), now=now + 60 * day), 0)
            self.assertTrue((longer_retention / "user-prompts.jsonl").exists())

    def test_holds_protect_whole_scene_and_release_without_resetting_age(self):
        from chat_erasure import ErasureJournal, subject_key
        with TemporaryDirectory() as directory:
            root = Path(directory)
            journal = ErasureJournal(root / "chat-erasure.sqlite3")
            now = time.time() + 32 * 86400

            def expire():
                return delete_expired_scene_logs(root, {"production": 30}, now=now, journal=journal)

            def make(actor):
                scene = SceneLog(root, "production", "discord", journal=journal)
                scene.prompt(100, "Player", "C001", "Hello", discord_user_id=actor)
                scene.reply(100, "C001", "Hunter", "Hi")
                return scene

            held = make("123")
            held.prompt(101, "Other", "C001", "Hi", discord_user_id="456")
            dependency = make("456")
            dependency.dependencies = {"123": 1}
            dependency.model_request(102, "C001", {"input": []})
            unrelated = make("456")
            malformed = make("456")
            (malformed.folder / "user-prompts.jsonl").write_text("{", encoding="utf-8")
            with journal.transaction() as db:
                db.execute("INSERT INTO evidence_holds VALUES (?)", (subject_key("123"),))
            self.assertEqual(expire(), 1)
            self.assertFalse(unrelated.folder.exists())
            self.assertEqual(len(list(held.folder.iterdir())), 2)
            self.assertTrue(dependency.folder.exists())
            self.assertTrue(malformed.folder.exists())
            with journal.transaction() as db:
                db.execute("DELETE FROM evidence_holds")
            self.assertEqual(expire(), 3)
            self.assertFalse(held.folder.exists())
            unknown = make("123")
            with journal.transaction() as db:
                db.execute("DROP TABLE evidence_holds")
            self.assertEqual(expire(), 0)
            self.assertTrue(unknown.folder.exists())

    def test_retention_config_defaults_and_rejects_invalid_values(self):
        self.assertEqual(scene_log_retention({}), {"production": 30})
        self.assertEqual(scene_log_retention({"production": None}), {"production": None})
        for invalid in (None, {"production": 0}, {"production": True}, {"production": "30"}, {"local": 7}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                scene_log_retention(invalid)

    async def test_scene_logs_separate_roles_and_keep_only_successful_posts(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            now, sent_id = 0, 200

            async def generate(channel, addressed, eligible, premise, transcript, facts):
                return json.dumps({"lines": [{"speaker": addressed, "text": "Delivered."},
                                              {"speaker": "C003", "text": "Never delivered."}]})

            async def send(channel, cid, line):
                nonlocal sent_id
                if line == "Never delivered.":
                    raise OSError("Simulated Discord send failure.")
                sent_id += 1
                return sent_id

            def make_log(guild_id, channel_id):
                return SceneLog(root, "production", "discord", guild_id=guild_id, channel_id=channel_id)

            service = SceneService(7, 20, None, send, generate_ensemble=generate, log_factory=make_log,
                                   clock=lambda: now)
            player = Incoming(100, 7, 20, 9, "@Lantern café\nKeep going.", addressed="C001",
                              display_name="Rowan", original_text="<@11> café\nKeep going.",
                              discord_user_id=1234567890123456789)
            with self.assertLogs("scene_service", level="WARNING"):
                await service.handle(player)
            await service.handle(player)
            scene_log = service.scenes[20].scene_log
            now = IDLE_SECONDS
            await service.expire_idle()

            prompts = records(scene_log.folder / "user-prompts.jsonl")
            replies = records(scene_log.folder / "agent-replies.jsonl")
            self.assertEqual(len(prompts), 1)
            self.assertEqual(prompts[0]["text"], player.original_text)
            self.assertEqual(prompts[0]["model_text"], player.text)
            self.assertEqual(prompts[0]["addressed_character"], "C001")
            self.assertEqual(prompts[0]["discord_user_id"], "1234567890123456789")
            self.assertEqual(prompts[0]["guild_id"], 7)
            self.assertEqual(prompts[0]["channel_id"], 20)
            self.assertEqual([row["kind"] for row in replies], ["dialogue"])
            self.assertEqual([row["message_id"] for row in replies], [201])
            self.assertEqual([row["sequence"] for row in prompts + replies], [1, 2])
            self.assertTrue(all(row["scene_id"] == scene_log.scene_id and row["turn_id"] == 100
                                for row in prompts + replies))
            self.assertTrue(all(row["timestamp"].endswith("+00:00") for row in prompts + replies))

            production = SceneLog(root, "production", "discord")
            production.prompt(101, "Player", "C009", "Production input.")
            self.assertEqual(production.folder.relative_to(root).parts[0], "production")
            self.assertFalse((production.folder / "agent-replies.jsonl").exists())

    def test_model_request_log_matches_the_api_body_without_headers(self):
        with TemporaryDirectory() as directory:
            scene = SceneLog(Path(directory), "production", "discord")
            scene.prompt(901, "Rowan", "C001", "What do you see?", discord_user_id=123)
            request = {"model": "test", "store": False, "input": [
                {"role": "developer", "content": {"fact": "The gate is closed."}},
                {"role": "user", "content": [
                    {"type": "input_text", "text": {"text": "What do you see?"}},
                    {"type": "input_image", "image_url": "https://example.test/image.png", "detail": "auto"},
                ]},
            ]}

            def intercept(http_request, timeout):
                [logged] = records(scene.folder / "model-requests.jsonl")
                self.assertEqual(logged["request"], json.loads(http_request.data))
                self.assertEqual(logged["scene_id"], scene.scene_id)
                self.assertEqual(logged["turn_id"], 901)
                self.assertEqual(logged["sequence"], 2)
                self.assertEqual(logged["addressed_character"], "C001")
                self.assertNotIn("sample-secret-key", json.dumps(logged))
                self.assertIn("fact: The gate is closed.", logged["request"]["input"][0]["content"])
                return BytesIO(b'{"status":"completed","usage":{},"output":'
                               b'[{"type":"message","content":[{"type":"output_text","text":"A gate."}]}]}')

            with patch("model_client.urlopen", side_effect=intercept):
                self.assertEqual(respond(request, "sample-secret-key",
                                         on_request=partial(scene.model_request, 901, "C001")), ("A gate.", {}))
