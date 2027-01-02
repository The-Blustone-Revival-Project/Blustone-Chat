import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from build_relationships import exchanges, generate, merge, validate
from ensemble import ensemble_payload


PAIR = ("C001", "C003")
NAMES = {"C001": "Lantern", "C003": "Nene"}
MISSING = {"dynamic": "", "play": "", "evidence": []}


def corpus():
    for scene in ("1", "2"):
        for i, speaker in enumerate(("C059", "C003", "C009")):
            yield dict(kind="story", language="EN", text_type="speech", character=speaker,
                       resource_id="r", scene_id=scene, entry_id=str(i), text="dialogue",
                       links=[{"OriginDialogID": str(i), "DestinationDialogID": str(i + 1),
                               "IsConnector": "true" if i else "false"}])


class RelationshipTests(unittest.TestCase):
    def setUp(self):
        self.roster = [dict(id=k, source_id=k) for k in ("C059", "C003", "C009")]
        self.lines = exchanges(corpus(), self.roster)[PAIR]
        self.notes = {"C001": {"dynamic": "Old friends", "play": "Understate",
                               "evidence": ["r/1/0", "r/2/0"]}, "C003": MISSING}

    def test_direct_links_only_and_alternate_identity(self):
        self.assertEqual(set(exchanges(corpus(), self.roster)), {PAIR})
        self.assertEqual(self.lines[0], ["r/1/0", "C001", "dialogue", ["r/1/1"]])
        self.assertEqual(self.lines[1][-1], [])
        self.assertFalse(exchanges(list(corpus())[:3], self.roster))

    def test_borrowed_missing_or_repeated_evidence_fails(self):
        validate(self.notes, PAIR, self.lines)
        for ref in ("r/2/1", "r/2/2", "r/1/0", "made-up"):
            self.notes["C001"]["evidence"][1] = ref
            with self.assertRaises(ValueError):
                validate(self.notes, PAIR, self.lines)

    def test_retry_rejects_invalid_citations_and_accounts_for_both_calls(self):
        wrong = dict(self.notes, C001=dict(self.notes["C001"], evidence=["r/1/1", "r/2/1"]))
        replies = [(json.dumps(n), {"total_tokens": 11}) for n in (wrong, self.notes)]
        with TemporaryDirectory() as directory, patch("build_relationships.OUT", Path(directory)), \
                patch("build_relationships.respond", side_effect=replies) as model:
            notes, usage = generate(PAIR, self.lines, NAMES, "test")
            self.assertEqual(notes, self.notes)
            self.assertEqual(usage["total_tokens"], 22)
            self.assertEqual(generate(PAIR, self.lines, NAMES, "test"), (self.notes, {}))
            self.assertEqual(model.call_count, 2)

    def test_cache_revalidates_and_source_changes_invalidate(self):
        with TemporaryDirectory() as directory, patch("build_relationships.OUT", Path(directory)), \
                patch("build_relationships.respond", return_value=(json.dumps(self.notes), {"total_tokens": 12})) as model:
            self.assertEqual(generate(PAIR, self.lines, NAMES, "test")[1]["total_tokens"], 12)
            self.assertEqual(generate(PAIR, self.lines, NAMES, "test")[1], {})
            self.lines[0][2] = "updated"
            generate(PAIR, self.lines, NAMES, "test")
            self.assertEqual(model.call_count, 2)
            for path in Path(directory).rglob("*.json"):
                path.write_text("{}", encoding="utf-8")
            with self.assertRaises(ValueError):
                generate(PAIR, self.lines, NAMES, "test")

    def test_new_acting_guidance_rebuilds_even_with_unchanged_dialogue(self):
        with TemporaryDirectory() as directory, patch("build_relationships.OUT", Path(directory)), \
                patch("build_relationships.respond", return_value=(json.dumps(self.notes), {})) as model:
            generate(PAIR, self.lines, NAMES, "test")
            with patch("build_relationships.GUIDANCE", "Revised acting direction"):
                generate(PAIR, self.lines, NAMES, "test")
                generate(PAIR, self.lines, NAMES, "test")
            self.assertEqual(model.call_count, 2)
            self.assertEqual(model.call_args.args[0]["input"][0]["content"]["instructions"],
                             "Revised acting direction")

    def test_only_current_peers_receive_direction_without_evidence_or_reciprocity(self):
        result = {"C001": {"C009": {"dynamic": "absent"}}, "C003": {"C001": {"dynamic": "stale"}}}
        merge(result, PAIR, self.notes)
        self.assertIn("C009", result["C001"])
        self.assertNotIn("C003", result)
        cast = {cid: {"name": name, "knowledge": [], "profile": {"character_direction": "", "locale_direction": []},
                      "relationships": result.get(cid, {})} for cid, name in NAMES.items()}
        cast["C059"] = cast.pop("C001")
        request = ensemble_payload(cast, "C059", "Hi", [], {})
        actors = request["input"][1]["content"]["characters_by_id"]
        self.assertEqual(actors["C059"]["relationships"], {"C003": {"dynamic": "Old friends", "play": "Understate"}})
        self.assertNotIn("relationships", actors["C003"])
        self.assertNotIn("Old friends", str(request["input"][0]))
