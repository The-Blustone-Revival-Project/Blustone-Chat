import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from build_comedy_directions import choose_samples, linked_samples, validate_results


class ComedyBuildTests(unittest.TestCase):
    def test_samples_follow_links_and_keep_forks_separate(self):
        def row(entry, char, targets):
            return {"kind": "story", "language": "EN", "resource_id": "deadbeef",
                    "scene_id": "1", "scene_title": "Test", "entry_id": entry,
                    "character": char, "speaker": char, "text_type": "speech",
                    "text": f"Line {entry}", "links": [
                        {"OriginDialogID": entry, "DestinationDialogID": dest} for dest in targets
                    ]}

        rows = [row("1", "other", ["3"]), row("2", "other", []),
                row("3", "target", ["4", "5"]), row("4", "other", []), row("5", "other", [])]
        with TemporaryDirectory() as directory:
            source = Path(directory)
            (source / "corpus.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
            [sample] = choose_samples(linked_samples(source, {"target"})["target"])
        self.assertEqual(sample["before_alternatives"], [["other", "Line 1"]])
        self.assertEqual(sample["after_alternatives"], [["other", "Line 4"], ["other", "Line 5"]])

    def test_rejects_off_character_citation_and_marks_sparse(self):
        batch = [{"id": "C022", "linked_samples": [], "isolated_lines": [{"ref": "battle/1"}]}]
        result = [{"id": "C022", "approach": "Use a restrained reaction.", "confidence": "supported",
                   "evidence": [{"ref": "battle/2", "note": "A reaction."}]}]
        with self.assertRaisesRegex(ValueError, "does not belong"):
            validate_results(result, batch)
        result[0]["evidence"][0]["ref"] = "battle/1"
        self.assertEqual(validate_results(result, batch)[0]["confidence"], "sparse")
