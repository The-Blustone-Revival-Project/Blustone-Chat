import unittest

from build_exchange_index import compile_index
from ensemble import ensemble_payload
from exchange_examples import examples


def actor(name):
    return dict(name=name, knowledge=[], profile=dict(character_direction="", locale_direction=""))


class ExchangeTests(unittest.TestCase):
    def setUp(self):
        self.rows = [
            ["a/1/1", "C003", "Whose umbrella?", ["a/1/3", "a/1/4", "a/1/5"]],
            ["a/1/2", "C001", "Unlinked umbrella", []],
            ["a/1/3", "C001", "Mine!", []],
            ["a/1/4", "C001", "Yours!", []],
            ["a/1/5", "C001", "Hello %missing%", []],
        ]
        self.notes = {"C001": {"C003": {}}, "C003": {"C001": {}}}
        self.cast = {"C059": actor("Summer Lantern"), "C003": actor("Nene")}
        self.spoken = [dict(addressed="Nene", text="Bring an umbrella")]
        self.index()

    def index(self):
        data = compile_index({("C001", "C003"): self.rows}, self.notes, set())
        self.cast["C059"]["exchanges"] = data.get("C001", {})

    def test_direct_links_and_variant_binding(self):
        entries = self.cast["C059"]["exchanges"]["C003"]
        self.assertEqual([r["lines"][1] for r in entries], ["Mine!", "Yours!"])
        payload = ensemble_payload(self.cast, "C003", "", self.spoken, {})
        samples = payload["input"][-1]["content"]["historical_exchanges"]
        self.assertEqual(len(samples), 1)
        self.assertEqual([r["speaker"] for r in samples[0]], ["C003", "C059"])
        self.assertNotIn("a/1/", str(payload))
        self.assertNotIn("umbrella", str(payload["input"][:-1]))

    def test_knowledge_wins_and_is_preserved(self):
        self.cast["C003"]["knowledge"] = [dict(kind="heard", fact="Rain", source="a/1/0,1")]
        payload = ensemble_payload(self.cast, "C003", "", self.spoken, {})
        self.assertNotIn("historical_exchanges", str(payload))
        self.assertIn("Rain", str(payload))

    def test_no_stale_topic_or_ambiguous_cast(self):
        for rows in [[], [dict(self.spoken[0], earlier=True)],
                     self.spoken + [dict(addressed="Nene", text="Hi Lantern!")]]:
            self.assertEqual(examples(self.cast, "C003", rows), [])
        self.assertFalse(examples({"C059": self.cast["C059"]}, "C059", self.spoken))
        self.assertFalse(examples(dict(self.cast, C001=actor("Lantern")), "C003", self.spoken))
        self.notes.pop("C003")
        self.index()
        self.assertFalse(examples(self.cast, "C003", self.spoken))

    def test_budget_and_scene_diversity(self):
        for i in range(3):
            self.rows.extend([[f"{i}/1/1", "C001", f"Umbrella {i}" + "a"*125, [f"{i}/1/2"]],
                              [f"{i}/1/2", "C003", str(i) + "b"*125, []]])
        self.index()
        self.assertEqual(len(examples(self.cast, "C003", self.spoken)), 2)
        self.rows = self.rows[5:]
        self.index()
        self.assertEqual(len(examples(self.cast, "C003", self.spoken)), 1)
