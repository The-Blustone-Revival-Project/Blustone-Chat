from datetime import datetime, timezone
import unittest
from unittest.mock import patch

from discord_service import natara_reply
from service_health import UNKNOWN, asks_service_health, describe


class ServiceHealthTests(unittest.TestCase):
    def test_conversational_dm_survives_model_request_serialization(self):
        captured = []

        def model(wire, key, on_request):
            captured.extend(wire["input"])
            return {"output": [{"type": "message", "content": [
                {"type": "output_text", "text": "PlatformV is ready."}]}], "usage": {}}

        with patch("model_client._send_response", side_effect=model):
            reply = natara_reply("How is PlatformV?", "PlatformV is ready.", direct_message=True,
                                 operating_characters=["Lantern"], key="test")
        self.assertEqual(reply, "PlatformV is ready.")
        prefix = captured[0]["content"][0]
        self.assertEqual(prefix["prompt_cache_breakpoint"], {"mode": "explicit"})
        self.assertNotIn("public_health:", prefix["text"])
        self.assertIn("service_roles:", prefix["text"])
        self.assertIn("<t:1688688000:F>", prefix["text"])
        self.assertIn("manages transport sessions", prefix["text"].replace("\n", " "))
        self.assertIn("public_health:", captured[1]["content"])
        self.assertIn("operating_character_bots:\n- Lantern", captured[1]["content"])
        self.assertIn("message: How is PlatformV?", captured[2]["content"])

    def test_development_invite_only_reaches_the_model_in_direct_messages(self):
        with patch("discord_service.respond", return_value=("Contact the developers.", {})) as model:
            for direct_message in (True, False):
                natara_reply("Where can I leave feedback?", "Unknown", direct_message=direct_message,
                             operating_characters=[], key="test", development_invite="https://discord.gg/example")
                context = model.call_args.args[0]["input"][1]["content"]
                self.assertEqual("development_discord_invite" in context, direct_message)

    def test_report_requires_fresh_round_and_fresh_individual_observations(self):
        now = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
        fresh = "2026-12-17T11:59:00Z"
        old = "2026-12-17T11:56:00Z"
        report = {
            "generated_at": fresh,
            "services": [
                {"id": "pv", "state": "operational", "scope": "internal", "checked_at": fresh},
                {"id": "transport", "state": "operational", "checked_at": old},
                {"id": "chat", "state": "not_configured", "checked_at": fresh},
            ],
            "catalog": {"state": "available", "checked_at": fresh},
            "game_servers": [{"id": 1, "name": "Test", "source": "pv_catalog",
                              "state": "maintenance", "checked_at": fresh}],
        }
        status = describe(report, now=now)
        self.assertIn("<t:1797508740:F>", status)
        self.assertIn("🟢 **PlatformV** — Operational", status)
        self.assertIn("⚪ **Transport** — Unknown", status)
        self.assertIn("⚫ **Chat** — Not configured", status)
        self.assertIn("🟡 **Test (#1)** — Maintenance or readiness issue", status)
        report["catalog"]["checked_at"] = old
        self.assertIn("⚪ **World availability** — Unknown", describe(report, now=now))
        report["generated_at"] = "2026-12-17T12:02:00Z"
        self.assertEqual(describe(report, now=now), UNKNOWN)

    def test_chat_routes_service_questions_without_routing_account_status(self):
        self.assertTrue(asks_service_health("<@123> How are the servers doing?"))
        self.assertTrue(asks_service_health("Is Platform-V up?"))
        self.assertFalse(asks_service_health("What's my account status?"))
