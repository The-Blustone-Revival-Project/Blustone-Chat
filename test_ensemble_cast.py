import unittest

from build_ensemble_cast import dialogue_index, partners
from discord_config import relevant_knowledge
from ensemble import ensemble_payload


class CastTests(unittest.TestCase):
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
