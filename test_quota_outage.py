import asyncio
from contextlib import asynccontextmanager
from io import BytesIO
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
from urllib.error import HTTPError

from ai_profiles import AIProfiles
from discord_service import run
from model_client import ModelQuotaExhausted, ModelTemporarilyUnavailable, respond
from scene_service import CUSTOMER_SERVICE


class QuotaProviderTests(unittest.TestCase):
    def test_credit_exhaustion_is_distinct_from_ordinary_throttling(self):
        request = {"input": [{"role": "user", "content": {"text": "Test"}}]}
        for code, expected in (("credit_balance_exhausted", ModelQuotaExhausted),
                               ("insufficient_quota", ModelQuotaExhausted),
                               ("project_spend_limit_exceeded", ModelQuotaExhausted),
                               ("rate_limit_exceeded", ModelTemporarilyUnavailable),
                               ("slow_down", ModelTemporarilyUnavailable)):
            body = BytesIO(json.dumps({"error": {"code": code}}).encode())
            error = HTTPError("https://example.test", 429, "Rejected", {}, body)
            with patch("model_client.urlopen", side_effect=error), self.assertRaises(expected) as result:
                respond(request, "dummy")
            self.assertIs(type(result.exception), expected)


class DiscordQuotaTests(unittest.IsolatedAsyncioTestCase):
    async def test_natara_alone_routes_scenes_and_announces_closure(self):
        account_ids = {"C001": 11, "C003": 12, CUSTOMER_SERVICE: 13}
        clients, posts = {}, []
        channel = NS(id=20)
        guild = NS(id=10)
        actors_ready = asyncio.Event()

        class Client:
            def __init__(self, **kwargs):
                self.intents = kwargs["intents"]
                self.statuses = []
                self.closed = asyncio.Event()
                self.guilds = [guild]

            def event(self, event):
                setattr(self, event.__name__, event)

            async def login(self, cid):
                clients[cid] = self
                self.user = NS(id=account_ids[cid])
                self.application = NS(flags=NS(gateway_message_content=cid == CUSTOMER_SERVICE,
                                               gateway_message_content_limited=False))

            async def connect(self):
                await self.on_ready()
                await self.closed.wait()

            def is_ready(self):
                return not self.closed.is_set()

            async def close(self):
                self.closed.set()

            def get_channel(self, channel_id):
                return channel

            def get_partial_messageable(self, channel_id, *, guild_id):
                return self

            @asynccontextmanager
            async def typing(self):
                yield

            async def change_presence(self, *, status):
                self.statuses.append(status)

            async def send(self, text, **kwargs):
                posts.append((self.user.id, text))
                return NS(id=len(posts))

        def player_message(message_id, target):
            return NS(id=message_id, author=NS(id=90, name="rowan", display_name="Rowan", bot=False),
                      guild=guild, channel=channel, webhook_id=None, reference=None,
                      mentions=[NS(id=target)], content=f"<@{target}> Hello.")

        class DiscordError(Exception):
            pass

        discord = NS(app_commands=NS(CommandTree=lambda _: NS(sync=AsyncMock())), Client=Client, Intents=NS(none=lambda: NS(message_content=False)),
                     ChannelType=NS(private="private"),
                     Status=NS(invisible="invisible"),
                     AllowedMentions=NS(none=lambda: None), DiscordException=DiscordError,
                     HTTPException=DiscordError, LoginFailure=DiscordError, PrivilegedIntentsRequired=DiscordError)
        config = NS(ai_profiles=AIProfiles(), tokens={cid: cid for cid in account_ids},
                    names={"C001": "Lantern", "C003": "Nene", CUSTOMER_SERVICE: "Natara"},
                    llm_token="dummy", portrait_cdn_base_url="", fan_art_cdn_base_url="",
                    fan_art_max_records=0, fan_art_max_viewed_records=0, max_hunter_bots=3,
                    knowledge_limits={}, max_prior_scene_segments=5, scene_timeout_minutes=10,
                    scene_ttl_minutes=60, status_page_url="https://status.example.invalid/", administrators=set(),
                    development_discord_invite_url="", developer_discord_ids=(), developers={})
        cast = {cid: {"name": config.names[cid], "profile": {"character_direction": "Direct",
                 "locale_direction": []}, "knowledge": []} for cid in ("C001", "C003")}

        def log_info(message, *args):
            if message.startswith("Connected "):
                actors_ready.set()

        @asynccontextmanager
        async def skip_pacing(*args):
            yield

        count = 0

        def model_reply(request, key, **kwargs):
            nonlocal count
            count += 1
            context = request["input"][1]["content"]
            if count == 1:
                self.assertEqual(tuple(context["characters_by_id"]), ("C003", "C001"))
                lines = [{"speaker": "C003", "text": "I’m first!"}, {"speaker": "C001", "text": "I’m here too."}]
            elif count == 2:
                self.assertEqual(context["addressed_character"], "C001")
                lines = [{"speaker": "C001", "text": "I heard the follow-up."}]
            else:
                raise ModelQuotaExhausted("credit_balance_exhausted")
            return json.dumps({"lines": lines}), {}

        with (patch("discord_service.accessible", return_value=True),
              patch("discord_service.create_pv_views", return_value=NS(sync=AsyncMock())),
              patch("discord_service.ServiceHealth.poll", new_callable=AsyncMock),
              patch("discord_service.natara_reply", side_effect=RuntimeError("offline fixture")) as natara_model,
              patch("discord_service.log.info", side_effect=log_info),
              patch("discord_service.ensemble_typing", side_effect=skip_pacing),
              patch("discord_service.RememberedFacts", return_value=NS(for_character=lambda cid: ([], []))),
              patch("discord_service.PlayerFeedback"),
              patch("discord_service.respond", side_effect=model_reply) as model,
              patch("discord_service.remember_reply", return_value="Saved to this character’s knowledge.") as remember):
            worker = asyncio.create_task(run(discord, config, cast, {"facts": [], "hunters": []}, {}, []))
            try:
                await asyncio.wait_for(actors_ready.wait(), 1)
                natara = clients[CUSTOMER_SERVICE]
                self.assertTrue(natara.intents.message_content)
                self.assertTrue(natara.intents.guild_messages)
                self.assertTrue(natara.intents.dm_messages)
                for cid in ("C001", "C003"):
                    self.assertFalse(clients[cid].intents.guild_messages)
                    self.assertFalse(clients[cid].intents.message_content)
                    self.assertFalse(clients[cid].intents.dm_messages)
                    self.assertFalse(hasattr(clients[cid], "on_message"))
                mention = player_message(97, 13)
                await natara.on_message(mention)
                reply = player_message(98, 13)
                reply.mentions = []
                reply.reference = NS(resolved=NS(author=natara.user))
                await natara.on_message(reply)
                dm = player_message(99, 13)
                dm.guild, dm.channel, dm.mentions = None, NS(id=21, type="private", send=natara.send, typing=natara.typing), []
                await natara.on_message(dm)
                dm.channel.type = "group"
                await natara.on_message(dm)
                dm.channel.type = "private"
                model.assert_not_called()
                self.assertEqual(natara_model.call_count, 3)
                self.assertEqual(len(natara_model.call_args_list[1].kwargs["history"]), 1)
                self.assertEqual(natara_model.call_args_list[2].kwargs["history"], ())
                self.assertEqual(natara_model.call_args.kwargs["operating_characters"], ["Lantern", "Nene"])
                self.assertEqual([record[0] for record in posts], [13, 13, 13])
                self.assertTrue(all("having trouble replying right now" in text for _, text in posts))

                tagged = player_message(100, 12)
                tagged.mentions.append(NS(id=11))
                tagged.content = "<@12> <@11> Hello."
                await natara.on_message(tagged)
                followup = player_message(101, 11)
                followup.mentions, followup.content = [], "Do you see it?"
                await natara.on_message(followup)
                self.assertEqual([record[0] for record in posts[3:]], [12, 11, 11])

                command = player_message(102, 12)
                command.content = "<@12> !remember character The gate closes at sundown."
                await natara.on_message(command)
                self.assertEqual(posts[-1][0], 12)
                self.assertEqual(remember.call_args.args[3:], ("C003", "character", "The gate closes at sundown."))

                followup.id = 103
                with self.assertLogs("discord_service", level="WARNING"):
                    await natara.on_message(followup)
                await natara.on_message(player_message(104, 13))
                await natara.on_message(player_message(105, 12))
                dm.id = 106
                await natara.on_message(dm)
                self.assertEqual(model.call_count, 3)
                self.assertEqual([record[0] for record in posts], [13] * 3 + [12, 11, 11, 12] + [13] * 3)
                for _, text in posts[7:]:
                    self.assertIn("Blustone remains closed for maintenance.", text)
                for _, text in posts[7:]:
                    self.assertIn("Character appearances are closed", text)
                    self.assertIn("run out of API credits", text)
                self.assertEqual(clients["C001"].statuses, ["invisible"])
                self.assertEqual(clients["C003"].statuses, ["invisible"])
                self.assertEqual(clients[CUSTOMER_SERVICE].statuses, [])
            finally:
                worker.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await worker
