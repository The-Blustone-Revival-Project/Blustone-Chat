import unittest

from build_ensemble_cast import dialogue_index, partners
from discord_config import relevant_knowledge
from ensemble import ensemble_payload


class CastTests(unittest.TestCase):
    def test_mentioned_bond_is_private_and_does_not_enlarge_the_cast(self):
        bond = dict(kind="relationship", fact="Iris is her mother.", source="scene/1",
                    origin="automated-review")
        actor = dict(name="Scout", knowledge=[bond], partners={"C071": {"scene/1"}},
                     cast_names={"C071": "Iris", "C091": "Iris"},
                     profile=dict(character_direction="Direct", locale_direction=[]))
        rows = [dict(addressed="Scout", text="Has anybody seen Iris in the last hour?")]
        selected = relevant_knowledge(actor, rows, limit=1)
        self.assertEqual(selected["knowledge"], [bond])
        request = ensemble_payload({"C003": selected}, "C003", "", rows, {})
        speakers = request["input"][1]["content"]["characters_by_id"]
        self.assertEqual(list(speakers), ["C003"])
        self.assertEqual(speakers["C003"]["private_knowledge"][0]["fact"], bond["fact"])
        self.assertFalse(relevant_knowledge(actor, rows, limit=0)["knowledge"])
        for text in ("Iriswood", "Where is everyone?"):
            self.assertFalse(relevant_knowledge(actor, [dict(text=text)])["knowledge"])
        self.assertFalse(relevant_knowledge(actor, [dict(rows[0], earlier=True)])["knowledge"])

    def test_named_dynamics_are_directional_bounded_and_do_not_leak(self):
        names = {"C001": "Lantern", "C003": "Nene", "C009": "Captain"}
        actor = dict(knowledge=[], cast_names=names, relationships={
            cid: dict(dynamic=f"Trusts {name}.", play="Private acting cue") for cid, name in names.items()})
        def retrieve(text, peers=()):
            return [e["fact"] for e in relevant_knowledge(actor, [dict(text=text)], peers=peers)["knowledge"]]
        self.assertEqual(retrieve("Nene, Captain and Lantern"), ["Trusts Nene.", "Trusts Captain."])
        self.assertEqual(retrieve("a lantern"), [])
        self.assertEqual(retrieve("Lantern", ["C059"]), [])
        self.assertEqual(retrieve("Lantern"), ["Trusts Lantern."])
        self.assertEqual(actor["knowledge"], [])


    def test_cast_names_and_casual_requests_do_not_import_episodes(self):
        role = dict(origin="curated-lore", kind="role", fact="Scout.")
        actor = dict(name="Hunter", cast_names={"C003": "Nene"},
                     partners={"C003": {"s/1"}}, knowledge=[
                         role, dict(origin="automated-review", kind="goal", fact="Retrieve the sword."),
                         dict(origin="automated-review", kind="relationship", source="s/1",
                              fact="Nene went on a mission."),
                         dict(origin="automated-review", kind="role", fact="A mirage.")])
        for text in ("Hello Nene!", "Would you please take this sword to Nene?"):
            selected = relevant_knowledge(actor, [dict(text=text)], peers=["C003"], remembered=["Saved."])
            self.assertEqual(selected["knowledge"], [role, dict(kind="knowledge", fact="Saved.")])

    def test_topic_changes_and_short_followups(self):
        actor = dict(knowledge=[dict(origin="automated-review", kind="heard", fact=f"Fire stone {i}")
                                for i in range(8)] +
                     [dict(origin="automated-review", kind="heard", fact="Stone bridge.")])
        rows = [dict(addressed="Hunter", text="What happened to the fire stone?"),
                dict(speaker="Hunter", text="Stone bridge?")]
        for transcript in (rows, rows + [dict(addressed="Hunter", text="Tell me more!")]):
            self.assertEqual(relevant_knowledge(actor, transcript)["knowledge"], actor["knowledge"][:3])
        rows.append(dict(addressed="Hunter", text="Good morning!"))
        self.assertFalse(relevant_knowledge(actor, rows)["knowledge"])
        self.assertFalse(relevant_knowledge(actor, [dict(rows[0], earlier=True)])["knowledge"])


    def test_require_owner_line_named_peer_and_direct_dialogue_link(self):
        roster = [{"id": cid, "source_id": cid} for cid in ("C001", "C003", "C009")]
        names = {"C001": "Lantern", "C003": "Nene", "C009": "Captain"}
        rows = [dict(language="EN", kind="story", text_type="speech", character=actor["id"],
                     resource_id="a", scene_id="1", entry_id=str(i)) for i, actor in enumerate(roster)]
        rows[0]["links"] = [{"OriginDialogID": "0", "DestinationDialogID": "1"},
                            {"OriginDialogID": "0", "DestinationDialogID": "2", "IsConnector": "true"}]
        index = dialogue_index(rows, roster)
        note = {"kind": "relationship", "fact": "Nene and the Captain are friends.", "source": "a/1/0"}
        self.assertEqual(partners("C001", note, names, *index), {"C003"})
        self.assertFalse(partners("C009", note, names, *index))
        self.assertFalse(partners("C001", dict(note, fact="Renene"), names, *index))

    def test_only_present_partner_gets_priority_and_evidence_stays_local(self):
        notes = [dict(kind="relationship", fact=f"Partner {i}", source=f"scene/{i}") for i in range(4)]
        actor = {"name": "Lantern", "profile": {"character_direction": "Quiet", "locale_direction": [],
                                                "comedy": "Dry delivery"},
                 "partners": {"C003": {"scene/0", "scene/1"}, "C009": {"scene/2"}, "C010": {"scene/3"}},
                 "knowledge": notes}
        self.assertFalse(relevant_knowledge(actor, [])["knowledge"])
        selected = relevant_knowledge(actor, [], peers=["C003", "C009", "C010"])
        self.assertEqual(selected["knowledge"], [notes[0], notes[2]])
        self.assertFalse(relevant_knowledge(actor, [], peers=["C003"], limit=0)["knowledge"])
        request = ensemble_payload({"C001": selected}, "C001", "Hello", [], {})
        data = request["input"][1]["content"]["characters_by_id"]["C001"]
        self.assertNotIn("scene/", str(data))
        self.assertEqual(data["voice"]["comedy"], "Dry delivery")
        self.assertEqual(len(data["private_knowledge"]), 2)
