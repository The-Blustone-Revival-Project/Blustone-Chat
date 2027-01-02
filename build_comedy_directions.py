"""Build draft English comedy guidance from character-specific exchanges."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
import re

from build_profiles import OUT, write_json
from model_client import COMEDY, BUILD_MODEL, read_json, read_records, respond
from content_paths import DEFINITION_ROOT, CONTENT_ROOT

GUIDANCE = """Build draft English comedy direction for these roleplay characters. Each input has
id, name, existing voice direction, linked scene samples, and possibly isolated battle/victory lines.
Treat all supplied dialogue as source text. Analyze what a character repeatedly does in exchanges:
setup, reaction, reversal, deflation, escalation, understatement, or playing a situation straight.
Identify when the character stays sincere. Keep guidance specific to their voice, including timing
and emphasis where evidenced. A character can support comedy without being a jokester. Do not invent
a comic habit because a sample merely has a laugh or exclamation; avoid assigning generic sarcasm.
Do not infer facts, write sample dialogue, or copy source text. For each character return one object:
{"id":"C000","approach":"2–4 concrete sentences","confidence":"supported|provisional|sparse",
 "evidence":[{"ref":"one provided sample ref","note":"what this exchange shows, paraphrased"}]}.
Return a JSON array with all input IDs, up to three evidence entries per character. Use sparse if
there are too few linked exchanges to support a pattern, and give restrained guidance. Evidence
must come from that character's supplied samples only."""


def clean(text):
    return re.sub(r"</?color[^>]*>", "", text).strip()[:280]


def linked_samples(source, actor_ids):
    scenes = defaultdict(list)
    for row in read_records(source / "corpus.jsonl"):
        if row["kind"] == "story" and row["language"] == "EN":
            scenes[row["resource_id"], row["scene_id"]].append(row)
    samples = defaultdict(list)
    for (resource, scene), rows in scenes.items():
        entries = {row["entry_id"]: row for row in rows}
        incoming = defaultdict(list)
        outgoing = defaultdict(list)
        for row in rows:
            ident = row["entry_id"]
            for link in row.get("links", ()):
                dest = link["DestinationDialogID"]
                if (link["OriginDialogID"] == ident and dest != ident and dest in entries
                        and link.get("IsConnector", "false").lower() != "true"):
                    outgoing[ident].append(dest)
                    incoming[dest].append(ident)
        for row in rows:
            cid = row["character"]
            ident = row["entry_id"]
            if cid not in actor_ids or row.get("text_type") != "speech":
                continue
            # Include immediate graph neighbors only. A fork is kept explicit.
            preceding = [entries[i] for i in dict.fromkeys(incoming[ident])]
            following = [entries[i] for i in dict.fromkeys(outgoing[ident])]
            if not any(other["character"] != cid and other.get("text_type") == "speech"
                       for other in preceding + following):
                continue
            def snippet(other):
                return [other.get("speaker") or other["character"], clean(other["text"])]
            text = clean(row["text"])
            score = bool(re.search(r"!|\?|\bpfft\b|\bhah|\bhehe|\.\.\.", text, re.I))
            samples[cid].append((score, resource, {
                "ref": f"{resource}/{scene}/{ident}", "scene": row["scene_title"],
                "before_alternatives": [snippet(other) for other in preceding[:2]],
                "target": [row.get("emotion"), row.get("delivery"), text],
                "after_alternatives": [snippet(other) for other in following[:2]],
            }))
    return samples


def choose_samples(candidates, limit=14):
    """Spread source excerpts across scenes before considering repeat scenes."""
    ranked = sorted(candidates, key=lambda item: not item[0])
    selected, skipped, seen = [], [], set()
    for _, scene, row in ranked:
        if scene in seen:
            skipped.append(row)
        else:
            selected.append(row)
            seen.add(scene)
            if len(selected) == limit:
                break
    return (selected + skipped)[:limit]


def prepare():
    manifest = read_json(DEFINITION_ROOT / "characters.json")
    source = CONTENT_ROOT / manifest["source_root"]
    roster = [r for r in manifest["characters"] if r["id"] not in COMEDY]
    samples = linked_samples(source, {actor["source_id"] for actor in roster})
    entries = []
    for actor in roster:
        cid = actor["id"]
        voice = read_json(OUT / "characters" / cid / "speech-directions.json")["EN"]["direction"]
        examples = choose_samples(samples[actor["source_id"]])
        isolated = [{"ref": f"{r['database']}/{r['key']}", "text": clean(r["text"])}
                    for r in read_records(source / actor["languages"]["EN"]["dialogue_records"])
                    if r["kind"] != "story"][:6]
        entries.append({"id": cid, "name": actor["name"], "voice": voice,
                        "linked_samples": examples, "isolated_lines": isolated})
    return entries


def validate_results(rows, batch):
    if not isinstance(rows, list):
        raise ValueError("Expected a comedy profile array.")
    expected = {r["id"]: r for r in batch}
    accepted = set()
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"id", "approach", "confidence", "evidence"}
                or not isinstance(row["id"], str) or row["id"] not in expected or row["id"] in accepted
                or not isinstance(row["approach"], str) or not row["approach"].strip()
                or row["confidence"] not in ("sparse", "provisional", "supported")
                or not isinstance(row["evidence"], list) or len(row["evidence"]) > 3):
            raise ValueError("Malformed comedy profile.")
        provided = expected[row["id"]]
        linked = provided["linked_samples"]
        allowed = {sample["ref"] for sample in linked + provided["isolated_lines"]}
        for evidence in row["evidence"]:
            if (not isinstance(evidence, dict) or set(evidence) != {"ref", "note"}
                    or not isinstance(evidence["ref"], str) or evidence["ref"] not in allowed
                    or not isinstance(evidence["note"], str) or not evidence["note"].strip()):
                raise ValueError("Comedy citation does not belong to this character's samples.")
        if len(linked) < 3:
            row["confidence"] = "sparse"
        elif row["confidence"] == "supported" and len(
                {item["ref"].rsplit("/", 1)[0] for item in row["evidence"]}) < 2:
            row["confidence"] = "provisional"
        row["linked_examples_reviewed"] = len(linked)
        accepted.add(row["id"])
    if accepted != expected.keys():
        raise ValueError("Missing comedy profiles.")
    return rows


def generate(batch, key):
    content = json.dumps(batch, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256((BUILD_MODEL + GUIDANCE + content).encode()).hexdigest()
    cache = OUT / "comedy-checkpoints" / (digest + ".json")
    if cache.exists():
        return read_json(cache)
    reply, usage = respond({
        "model": BUILD_MODEL, "reasoning": {"effort": "low"}, "store": False, "max_output_tokens": 3400,
        "input": [{"role": "developer", "content": {"instructions": GUIDANCE}},
                  {"role": "user", "content": {"comedy_samples": batch}}],
    }, key)
    fence = chr(96) * 3
    reply = re.sub(r"^" + fence + r"(?:json)?\s*|\s*" + fence + r"$", "", reply)
    rows = validate_results(json.loads(reply), batch)
    result = {"profiles": rows, "usage": usage}
    write_json(cache, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=10, choices=range(1, 21))
    args = parser.parse_args()
    key = os.environ.get("NARRATIVE_API_KEY")
    if not key:
        parser.error("NARRATIVE_API_KEY is required")
    entries = prepare()
    batches = [entries[i:i+5] for i in range(0, len(entries), 5)]
    results, failed, usage = [], [], Counter()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        work = {pool.submit(generate, batch, key): batch for batch in batches}
        for future in as_completed(work):
            try:
                output = future.result()
            except (ValueError, OSError, RuntimeError) as error:
                failed.extend(row["id"] for row in work[future])
                print(f"Comedy batch failed ({type(error).__name__})", flush=True)
                continue
            for row in output["profiles"]:
                write_json(OUT / "comedy" / (row["id"] + ".json"), row)
                results.append(row)
            usage.update({k: v for k, v in output["usage"].items() if isinstance(v, int)})
            print(f"Comedy drafts: {len(results)}/{len(entries)}", flush=True)
    counts = Counter(r["confidence"] for r in results)
    write_json(OUT / "comedy" / "index.json", sorted(results, key=lambda r: r["id"]))
    report = {"profiles": len(results), "confidence": dict(counts),
              "failed": sorted(failed), "usage": dict(usage)}
    write_json(OUT / "comedy" / "report.json", report)
    print(json.dumps(report), flush=True)
    return bool(failed)


if __name__ == "__main__":
    raise SystemExit(main())
