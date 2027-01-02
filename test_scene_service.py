import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import yaml

from discord_service import accessible, addressing, player_name, read_environment, show_typing, TOKEN_NAMES
from build_profiles import extract_character_titles
from discord_config import load_common_knowledge, read_config, relevant_knowledge
from model_prompt import wire_request
from ensemble import ensemble_payload
from remembered_facts import RememberedFacts, parse_remember, remember_reply
from scene_service import CUSTOMER_SERVICE, IDLE_SECONDS, Incoming, SceneService


class SceneTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 0
        self.calls = []
        self.persona_facts = []
        self.posts = []
        self.fail_next = False
        self.line_count = 2

        async def generate(channel, cid, cast, premise, transcript, player_facts):
            self.calls.append((cid, transcript))
            self.persona_facts.append(player_facts)
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("private provider error")
            return json.dumps({"lines": [{"speaker": speaker, "text": f"Line from {speaker}"}
                                         for speaker in cast[:self.line_count]]})

        async def send(channel, cid, line):
            self.posts.append((channel, cid, line))
            return 1000 + len(self.posts)

        self.service = SceneService(1, 2, generate, send, clock=lambda: self.now)

    async def event(self, message_id, user=10, **changes):
        values = dict(guild_id=1, channel_id=2, author_id=user, text="Hello")
        values.update(changes)
        await self.service.handle(Incoming(message_id, **values))

    async def test_developer_status_follows_the_author_of_each_turn(self):
        await self.event(1, addressed="C001", verified_developer=True, display_name="Pat")
        self.assertTrue(self.calls[-1][1][-1]["verified_developer"])
        await self.event(2, user=22, addressed="C003", display_name="Pat")
        self.assertNotIn("verified_developer", self.calls[-1][1][-1])

    async def test_only_direct_address_opens_scene(self):
        await self.event(1, reply_to=1001)
        self.assertEqual(self.posts, [])
        await self.event(2, addressed="C003")
        self.assertEqual(self.posts[0][1], "C003")
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.calls[0][1][-1]["addressed"], "Nene")

    async def test_ignore_dms_automated_other_guild_and_channel(self):
        for i, changes in enumerate(({"guild_id": None}, {"automated": True},
                                     {"guild_id": 9}, {"channel_id": 7}), 1):
            await self.event(i, addressed="C001", **changes)
        self.assertFalse(self.calls)

    async def test_followups_and_reply_to_supporting_character(self):
        await self.event(1, addressed="C003")
        await self.event(2, user=11)
        self.assertEqual(len(self.posts), 2)
        await self.event(3)
        self.assertEqual(self.posts[2][1], "C009")
        await self.event(4, user=11, reply_to=1002)
        self.assertEqual(self.posts[4][1], self.posts[1][1])
        self.assertEqual(self.calls[2][1][-1]["speaker"], "Player 2")

    async def test_expiry_does_not_count_bot_activity_and_resets_context(self):
        await self.event(1, addressed="C001", text="Old premise")
        self.now = IDLE_SECONDS - 1
        await self.event(2, user=99, text="Off-topic")
        self.now = IDLE_SECONDS
        await self.event(3)
        self.assertEqual(self.posts[2:], [])
        await self.event(4, addressed="C009", text="New premise")
        self.assertEqual(self.calls[1][1], [{"speaker": "Player 1", "addressed": "Captain",
                                             "text": "New premise"}])

    async def test_sweep_expires_the_scene_thread_silently(self):
        await self.event(1, addressed=CUSTOMER_SERVICE)
        self.assertFalse(self.posts)
        await self.event(2, addressed="C001", channel_id=3, parent_id=2)
        self.now = IDLE_SECONDS
        await self.service.expire_idle()
        await self.service.expire_idle()
        self.assertNotIn(3, self.service.scenes)
        self.assertEqual(self.posts[2:], [])
        self.assertEqual(len(self.calls), 1)

    async def test_custom_scene_timeout_controls_sweep(self):
        self.service.idle_seconds = 15 * 60
        await self.event(1, addressed="C001")
        self.now = IDLE_SECONDS
        await self.service.expire_idle()
        self.assertIn(2, self.service.scenes)
        self.now = 15 * 60
        await self.service.expire_idle()
        self.assertNotIn(2, self.service.scenes)

    async def test_scene_ttl_expires_despite_recent_activity(self):
        self.service.ttl_seconds = 60
        await self.event(1, addressed="C001")
        self.now = 59
        await self.event(2)
        self.assertEqual(self.service.scenes[2].last_human, 59)
        self.now = 60
        await self.service.expire_idle()
        self.assertNotIn(2, self.service.scenes)
        await self.event(3, addressed="C009", text="Fresh scene")
        self.assertEqual(self.service.scenes[2].started_at, 60)
        self.assertEqual(len(self.service.scenes[2].segments), 1)

    async def test_direct_mention_after_expiry_starts_a_new_scene_silently(self):
        await self.event(1, addressed="C001")
        self.now = IDLE_SECONDS
        await self.event(2, addressed="C009")
        self.assertEqual(self.posts[2][1], "C009")
        self.assertNotIn(CUSTOMER_SERVICE, [post[1] for post in self.posts])

    async def test_threads_keep_distinct_scenes_and_duplicates_drop(self):
        await self.event(1, addressed="C001", text="First scene")
        await self.event(1, addressed="C001", text="Duplicate")
        await self.event(2, addressed="C009", channel_id=3, parent_id=2, text="Thread")
        self.assertEqual(len(self.posts), 4)
        self.assertEqual(self.calls[1][1][-1]["text"], "Thread")
        self.assertEqual(len(self.calls[1][1]), 1)

    async def test_duplicate_gateway_deliveries_create_one_turn(self):
        await asyncio.gather(*(self.event(1, addressed="C001") for _ in range(3)))
        self.assertEqual(len(self.service.scenes), 1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.posts), 2)

    async def test_discord_managed_mode_discoveries_across_channels_only_in_own_guild(self):
        self.service.channels = None
        await self.event(1, guild_id=9, channel_id=3, addressed="C001")
        await self.event(2, channel_id=3, addressed="C003")
        self.assertEqual(set(self.service.scenes), {3})
        self.assertEqual(self.posts[0][1], "C003")

    async def test_failed_ensemble_posts_nothing_and_next_turn_can_use_one_line(self):
        self.fail_next = True
        with self.assertLogs("scene_service", level="WARNING"):
            await self.event(1, addressed="C001")
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.posts)
        self.line_count = 1
        await self.event(2, addressed="C001")
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(len(self.calls), 2)

    async def test_three_speakers_share_one_generation(self):
        self.line_count = 3
        await self.event(1, addressed="C001")
        self.assertEqual([cid for _, cid, _ in self.posts], ["C001", "C003", "C009"])
        self.assertEqual(len(self.calls), 1)

    async def test_default_history_keeps_five_complete_prior_exchanges(self):
        await self.event(1, addressed="C001", text="Turn 1")
        for i in range(2, 9):
            await self.event(i, text=f"Turn {i}")
        direct = self.calls[-1][1]
        self.assertEqual([row["text"] for row in direct if "addressed" in row],
                         [f"Turn {i}" for i in range(3, 9)])
        self.assertEqual(len(direct), 16)
        self.assertEqual(direct[-1]["text"], "Turn 8")

    async def test_callback_uses_one_posted_exchange_then_expires(self):
        self.service.max_prior_scene_segments = 1
        self.service.callback_segments = 2
        await self.event(1, addressed="C001", text="A contraband waffle.")
        await self.event(2, text="Change subjects.")
        await self.event(3, text="Where did the waffle go?")
        earlier = [row for row in self.calls[-1][1] if row.get("earlier")]
        self.assertEqual(len(earlier), 3)
        self.assertEqual(earlier[0]["text"], "A contraband waffle.")
        self.assertTrue(all("earlier" not in row for segment in self.service.scenes[2].segments for row in segment))
        await self.event(4, text="Over here.")
        await self.event(5, text="Was that contraband?")
        self.assertFalse(any(row.get("earlier") for row in self.calls[-1][1]))

    async def test_callback_excludes_unposted_beats_and_can_be_disabled(self):
        self.service.max_prior_scene_segments = 1
        self.fail_next = True
        with self.assertLogs("scene_service", level="WARNING"):
            await self.event(1, addressed="C001", text="contraband")
        await self.event(2, text="Hello")
        await self.event(3, text="contraband")
        self.assertFalse(any(row.get("earlier") for row in self.calls[-1][1]))
        self.service.scenes.clear()
        self.service.callback_segments = 0
        await self.event(4, addressed="C001", text="waffles")
        await self.event(5, text="Hello")
        await self.event(6, text="waffles")
        self.assertFalse(self.service.scenes[2].earlier)

    async def test_zero_history_keeps_current_exchange_only(self):
        self.service.max_prior_scene_segments = 0
        await self.event(1, addressed="C001", text="Opening.")
        await self.event(2, text="Follow-up.")
        self.assertEqual([row["text"] for row in self.calls[-1][1]], ["Follow-up."])

    async def test_channel_availability_limits_direct_and_supporting_speakers(self):
        self.service.available = lambda channel: {
            2: ("C001", "C003"), 3: ("C001", "C009"),
        }[channel]
        await self.event(1, addressed="C009")
        self.assertFalse(self.posts)
        await self.event(2, addressed="C001")
        await self.event(3, addressed="C001", channel_id=3, parent_id=2)
        self.assertEqual([(ch, cid) for ch, cid, _ in self.posts],
                         [(2, "C001"), (2, "C003"), (3, "C001"), (3, "C009")])

    async def test_scene_requires_two_available_characters(self):
        self.service.available = lambda _: ("C001",)
        await self.event(1, addressed="C001")
        self.assertFalse(self.posts)

    async def test_scene_refreshes_cast_after_channel_permissions_change(self):
        current = ["C001", "C003"]
        self.service.available = lambda _: tuple(current)
        await self.event(1, addressed="C001")
        current[:] = ["C001", "C009"]
        await self.event(2)
        self.assertEqual([cid for _, cid, _ in self.posts], ["C001", "C003", "C009", "C001"])

    async def test_supplied_name_and_familiarity_follow_only_their_scene(self):
        await self.event(1, addressed="C001", persona_fact="Treat {display_name} as familiar.",
                         display_name="Discord name")
        await self.event(2, user=11, addressed="C001", channel_id=3, parent_id=2)
        self.assertEqual(self.calls[0][1][0]["speaker"], "Discord name")
        self.assertEqual(self.persona_facts[0], ("Treat Discord name as familiar.",))
        self.assertEqual(self.persona_facts[1], ())

    async def test_unconfigured_person_uses_discord_display_name(self):
        await self.event(1, addressed="C003", display_name="Rowan")
        self.assertEqual(self.calls[0][1][0]["speaker"], "Rowan")
        self.assertEqual(self.persona_facts[0], ())


class TypingTests(unittest.IsolatedAsyncioTestCase):
    async def test_typing_wraps_generation(self):
        actions = []

        class Destination:
            @asynccontextmanager
            async def typing(self):
                actions.append("start")
                try:
                    yield
                finally:
                    actions.append("stop")

        async with show_typing(Destination(), RuntimeError):
            actions.append("generate")
        self.assertEqual(actions, ["start", "generate", "stop"])

    async def test_typing_failure_still_allows_generation(self):
        class Destination:
            @asynccontextmanager
            async def typing(self):
                raise RuntimeError("Discord rejected typing")
                yield

        with self.assertLogs("discord_service", level="WARNING"):
            async with show_typing(Destination(), RuntimeError):
                generated = True
        self.assertTrue(generated)


class GatewayTests(unittest.TestCase):
    def test_display_name_is_single_line_printable_text(self):
        self.assertEqual(player_name("  Nene\n   Fan\x00 "), "Nene Fan")
        self.assertIsNone(player_name("\x00"))

    def test_full_store_retrieves_topic_alongside_foundational_context(self):
        core = [{"kind": "role", "fact": f"Retains crew duty {i}."} for i in range(20)]
        topic = {"kind": "witnessed", "fact": "Saw whales in the abyss.", "source": "local-reference"}
        irrelevant = {"kind": "belief", "fact": "Prefers fried chicken."}
        actor = {"knowledge": [*core, irrelevant, topic]}
        selected = relevant_knowledge(actor, [{"text": "Tell me about the whales in the abyss."}], limit=8)
        self.assertIn(topic, selected["knowledge"])
        self.assertNotIn(irrelevant, selected["knowledge"])
        self.assertLessEqual(len(selected["knowledge"]), 8)
        self.assertEqual(len(actor["knowledge"]), 22)

    def test_fact_types_rank_before_relevance(self):
        entries = [
            {"kind": kind, "fact": "Metrons found in Midgard."}
            for kind in ("witnessed", "motivation", "goal", "role", "common_knowledge")
        ]
        result = relevant_knowledge({"knowledge": entries}, [{"text": "Metrons"}], limit=5)
        self.assertEqual([e["kind"] for e in result["knowledge"]],
                         ["common_knowledge", "role", "goal", "witnessed", "motivation"])

    @patch("discord_config.roster_names", return_value={k: k for k in ("C001", "C003", "C009", "C026")})
    def test_config_requires_credentials_without_guild_or_channel_lists(self, _roster):
        raw = {
            "openai_api_key": "llm-secret",
            "discord_tokens": {"C001": "a", "C003": "b", "C009": "c", "C026": "d",
                               CUSTOMER_SERVICE: "natara"},
        }
        with TemporaryDirectory() as path:
            file = Path(path) / "local.json"
            file.write_text(json.dumps(raw), encoding="utf-8")
            config = read_config(file)
            self.assertEqual(set(config.tokens), {"C001", "C003", "C009", "C026", CUSTOMER_SERVICE})
            self.assertNotIn("llm-secret", repr(config))
            self.assertEqual(config.ai_profiles.customer_service.max_output_tokens, 4096)
            overrides = {"developer": {"model": "custom", "reasoning_effort": "medium", "max_output_tokens": 5000}}
            file.write_text(json.dumps(dict(raw, ai_profiles=overrides)), encoding="utf-8")
            profiles = read_config(file).ai_profiles
            self.assertEqual(profiles.developer.model, "custom")
            self.assertEqual(profiles.developer.reasoning_effort, "medium")
            self.assertEqual(profiles.developer.max_output_tokens, 5000)
            self.assertEqual(profiles.customer_service, config.ai_profiles.customer_service)
            self.assertEqual(config.supply_reasoning_effort, "low")
            file.write_text(json.dumps(dict(raw, supply_reasoning_effort="medium")), encoding="utf-8")
            self.assertEqual(read_config(file).supply_reasoning_effort, "medium")
            file.write_text(json.dumps(dict(raw, supply_reasoning_effort="huge")), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "supply_reasoning_effort"):
                read_config(file)
            file.write_text(json.dumps(raw), encoding="utf-8")
            self.assertEqual(config.scene_timeout_minutes, 10)
            raw["scene_timeout_minutes"] = 15
            file.write_text(json.dumps(raw), encoding="utf-8")
            self.assertEqual(read_config(file).scene_timeout_minutes, 15)
            raw["scene_timeout_minutes"] = True
            file.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "scene_timeout_minutes"):
                read_config(file)
            del raw["scene_timeout_minutes"]
            raw["discord_tokens"].pop(CUSTOMER_SERVICE)
            file.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Natara"):
                read_config(file)
            raw["guilds"] = {}
            file.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "discovered from Discord"):
                read_config(file)

    def test_channel_and_guild_permissions_gate_speaker(self):
        class Thread:
            id = 3
            guild = NS(id=1)
            archived = False
            locked = False
            member = None

            def permissions_for(self, member):
                return NS(view_channel=True, send_messages_in_threads=True, manage_threads=False)

            def is_private(self):
                return True

            def get_member(self, user_id):
                return self.member

        discord = NS(Thread=Thread)
        guild = NS(me=object(), get_thread=lambda _: None)
        client = NS(is_ready=lambda: True, get_guild=lambda gid: guild if gid == 1 else None, user=NS(id=7))
        thread = Thread()
        self.assertFalse(accessible(client, 1, thread, discord))
        thread.member = object()
        self.assertTrue(accessible(client, 1, thread, discord))
        self.assertFalse(accessible(client, 2, thread, discord))

    def test_live_prompt_excludes_evidence_and_build_metadata(self):
        cast = {"profile": {"character_direction": "Practical", "locale_direction": ["Plain"],
                            "median_characters": 55, "evidence": ["original line"]},
                "knowledge": [{"kind": "belief", "fact": "Thinks the trail is safe.",
                               "source": "test-citation", "origin": "build-tag"}],
                "identity": {"species": "Sapien", "affiliation": "Identifies as a Werewolf",
                             "evidence": ["identity-citation"]},
                "selected": ["sample line"], "all": "full dialogue"}
        request = ensemble_payload({"C001": dict(cast, name="Lantern")}, "C001", "A trail.", [], {})
        content = wire_request(request)["input"][1]["content"]
        self.assertIn("Practical", content)
        self.assertIn("Thinks the trail is safe.", content)
        self.assertEqual(yaml.safe_load(content)["characters_by_id"]["C001"]["identity"],
                         {"species": "Sapien", "affiliation": "Identifies as a Werewolf"})
        for metadata in ("median_characters", "original line", "test-citation",
                         "identity-citation", "build-tag", "sample line", "full dialogue"):
            self.assertNotIn(metadata, content)

    def test_shared_lore_loads_with_or_without_private_player_lore(self):
        with TemporaryDirectory() as folder:
            shared = Path(folder) / "shared.json"
            private = Path(folder) / "private.json"
            hunters = [{"id": "C001", "name": "Lantern", "title": "First Ever Hunter",
                        "portrait": "C001.png", "gender": "M", "element": "Fire",
                        "combat_class": "Offense"}]
            shared.write_text(json.dumps({"facts": ["Shared lore."], "hunters": hunters}),
                              encoding="utf-8")
            expected = {"facts": ("Shared lore.",), "hunters": hunters}
            self.assertEqual(load_common_knowledge(shared, private), (expected, {}))
            private.write_text(json.dumps({"discord_users": {"Player": "Player lore."}}), encoding="utf-8")
            self.assertEqual(load_common_knowledge(shared, private),
                             (expected, {"player": "Player lore."}))

    def test_remembering_requires_an_explicit_command_and_authorized_username(self):
        self.assertIsNone(parse_remember("<@123> please remember the gate."))
        self.assertIsNone(parse_remember("A quote: <@123> !remember common The gate is shut."))
        self.assertEqual(parse_remember("<@!123> !remember character\nThe gate is shut."),
                         (123, "character", "The gate is shut."))
        with TemporaryDirectory() as folder:
            path = Path(folder) / "facts.sqlite3"
            store = RememberedFacts(path)
            admins = {"developer"}
            self.assertIn("Only", remember_reply(store, admins, "impostor", "C001", "common", "Fake."))
            self.assertIn("Use", remember_reply(store, admins, "developer", "C001", "common", ""))
            self.assertIn("Saved", remember_reply(store, admins, "Developer", "C001", "character", "Private."))
            self.assertIn("Saved", remember_reply(store, admins, "developer", "C001", "common", "Shared."))
            self.assertIn("already", remember_reply(store, admins, "developer", "C001", "common", "Shared."))
            reopened = RememberedFacts(path)
            self.assertEqual(reopened.for_character("C001"), (["Shared."], ["Private."]))
            self.assertEqual(reopened.for_character("C003"), (["Shared."], []))
            actor = relevant_knowledge({"knowledge": []}, [], limit=1,
                                       remembered=reopened.for_character("C001")[1])
            self.assertEqual(actor["knowledge"], [{"kind": "knowledge", "fact": "Private."}])

    def test_shared_titles_are_outside_the_character_fact_limit(self):
        with TemporaryDirectory() as folder:
            export = Path(folder) / "live.jsonl"
            rows = [
                {"key": key, "value": {"EN": key, "JA": "Localized title"}}
                for key in ("000|TITLE", "001|TITLE", "003|SUMMARY", "499|TITLE", "500|TITLE", "1|TITLE")
            ]
            export.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
            titles = extract_character_titles(export)
        self.assertEqual(list(titles), ["001", "499"])
        self.assertEqual(titles["001"]["JA"], "Localized title")
        entries = [{"kind": "knowledge", "fact": f"Trail fact {i}."} for i in range(110)]
        actor = {"profile": {"character_direction": "Practical", "locale_direction": []},
                 "knowledge": entries}
        transcript = [{"text": "Tell me about the trail."}]
        selected = relevant_knowledge(actor, transcript)
        common = {"hunters": [{"id": f"C{key}", "title": value["EN"]} for key, value in titles.items()],
                  "facts": ["A shared fact."]}
        request = ensemble_payload({"C001": dict(selected, name="Lantern")}, "C001", "A trail.", transcript, common)
        private = yaml.safe_load(wire_request(request)["input"][1]["content"])
        self.assertEqual(len(private["characters_by_id"]["C001"]["private_knowledge"]), 20)
        self.assertEqual(yaml.safe_load(wire_request(request)["input"][0]["content"][0]["text"])["common_knowledge"], common)

    def test_knowledge_caps_apply_to_baseline_and_relevant_facts(self):
        entries = [{"kind": kind, "fact": f"Market {kind} {i}."}
                   for kind in ("role", "goal", "knowledge") for i in range(30)]
        transcript = [{"text": "What do you know about the market?"}]
        actor = {"knowledge": entries}
        for options, expected in [({}, (20, 3, 2)), ({"limit": 8, "max_roles": 0, "max_goals": 4}, (8, 0, 4))]:
            facts = relevant_knowledge(actor, transcript, remembered=["The market closes soon."],
                                       **options)["knowledge"]
            self.assertEqual((len(facts), sum(e["kind"] == "role" for e in facts),
                              sum(e["kind"] == "goal" for e in facts)), expected)
            self.assertIn("The market closes soon.", [entry["fact"] for entry in facts])

    def test_actual_cast_mentions_are_deduplicated_in_message_order(self):
        tagged, text = addressing("<@17> <@!20> <@21> <@20> help", {20: "C003", 21: "C009"})
        self.assertEqual(tagged, ("C003", "C009"))
        self.assertEqual(text, "@player @Nene @Captain @Nene help")
        self.assertEqual(addressing("@Nene, help", {20: "C003"}), ((), "@Nene, help"))

    def test_missing_and_duplicate_tokens_are_rejected_without_echo(self):
        with patch.dict(os.environ, {"NARRATIVE_API_KEY": "dummy"}, clear=True):
            with self.assertRaisesRegex(ValueError, "BLUSTONE_LANTERN_TOKEN"):
                read_environment()
        values = dict.fromkeys(TOKEN_NAMES.values(), "secret")
        with patch.dict(os.environ, {"NARRATIVE_API_KEY": "dummy", **values}, clear=True):
            with self.assertRaisesRegex(ValueError, "separate bot token"):
                read_environment()


if __name__ == "__main__":
    unittest.main()
