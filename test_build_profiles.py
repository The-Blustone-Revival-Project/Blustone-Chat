import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from build_profiles import extract_batch, scene_payloads
from build_speech_directions import full_dialogue, sample, summarize


class ProfileBuildTests(unittest.TestCase):
    def test_full_dialogue_keeps_all_speech_without_sampling_or_truncating(self):
        spoken = [str(i) + "x" * 400 for i in range(30)]
        rows = [{"text": line, "text_type": "speech"} for line in spoken]
        rows.extend([{"text": "Scene instruction", "text_type": "action"},
                     {"text": "<color=red> </color>", "text_type": "speech"}])
        self.assertEqual(full_dialogue(rows), spoken)

    def test_localized_missing_entry_and_branch_are_preserved(self):
        def row(cid, entry, locale, links):
            return {"character": cid, "actor_id": cid, "entry_id": entry,
                    "scene_title": "Example", "text": locale,
                    "text_type": "speech", "links": links}

        link = {"OriginDialogID": "1", "DestinationDialogID": "2"}
        scenes = {("deadbeef", "1"): {
            "EN": [row("char-001", "1", "EN", [link])],
            "KO": [row("char-001", "1", "KO", [link]), row("char-003", "2", "KO", [])],
        }}
        [scene] = scene_payloads({"char-001": {}, "char-003": {}}, scenes)
        self.assertEqual(scene[2], ["char-001", "char-003"])
        self.assertEqual([r[-1] for r in scene[3]], ["EN", "KO"])
        self.assertEqual(scene[3][0][-2], ["2"])

    def test_facts_require_participation_and_valid_evidence_and_cache(self):
        scene = ["deadbeef/1", "Example", ["char-001", "char-003"], [
            ["1", "char-001", "", "char-003", "speech", ["2"], "First line"],
            ["2", "char-003", "", None, "speech", [], "Second line"],
        ]]
        candidates = [
            ["deadbeef/1", "char-003", "heard", "An explicit claim.", ["1"]],
            ["deadbeef/1", "char-001", "knowledge", "A private claim.", ["2"]],
            ["deadbeef/1", "char-003", "knowledge", "Missing evidence.", ["5"]],
            ["deadbeef/1", "char-009", "knowledge", "Absent character.", ["1"]],
        ]
        with TemporaryDirectory() as folder:
            answer = (json.dumps(candidates), {"input_tokens": 10})
            with patch("build_profiles.OUT", Path(folder)), patch("build_profiles.respond", return_value=answer) as model:
                result = extract_batch([scene], "test")
                self.assertEqual(result["facts"], candidates[:1])
                self.assertEqual(result["rejected"], 3)
                self.assertEqual(extract_batch([scene], "test"), result)
                model.assert_called_once()

    def test_speech_sampling_excludes_narration_and_duplicate_lines(self):
        rows = [
            {"kind": "story", "text_type": "narration", "text": "Narration"},
            {"kind": "story", "text_type": "speech", "text": "First"},
            {"kind": "story", "text_type": "speech", "text": "First"},
            {"kind": "battle", "text": "Second"},
        ]
        self.assertEqual(set(sample(rows)), {"First", "Second"})

    def test_speech_build_rejects_missing_locale(self):
        batch = [["C001", "EN", None, ["Example"]], ["C001", "JA", None, ["Example"]]]
        result = ([["C001", "EN", "A sufficiently detailed description."]], {"input_tokens": 10})
        with TemporaryDirectory() as folder:
            with patch("build_speech_directions.OUT", Path(folder)), patch(
                "build_speech_directions.respond", return_value=(json.dumps(result[0]), result[1])
            ):
                with self.assertRaisesRegex(ValueError, "Incomplete"):
                    summarize(batch, "test")


if __name__ == "__main__":
    unittest.main()
