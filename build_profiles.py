"""Build source-linked profiles for the filtered Blustone roster."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import re

from model_client import read_json, read_records, respond, BUILD_MODEL
from content_paths import DEFINITION_ROOT, BUILD_ROOT, CATALOG_ROOT, CONTENT_ROOT

OUT = BUILD_ROOT
KINDS = {"role", "goal", "relationship", "knowledge", "witnessed", "heard", "belief"}
GUIDANCE = """Extract roleplay knowledge from these Blustone scenes. Return a JSON array of arrays:
[scene key, character source ID, kind, concise paraphrase in English, [entry IDs as strings]].
Allowed kinds: role, goal, relationship, knowledge, witnessed, heard, belief.
Review every scene supplied. For each eligible character prioritize role, motivations, relationships,
durable world knowledge and meaningful events. Include an entry only when the character's own words,
direct exchange, or explicit narration establishes that they knew or experienced it. Cast membership
does not establish that they heard a line. Entry links describe alternative paths, not a merged
sequence. Preserve uncertainty: identify claims and accusations as such. Do not grant knowledge of
another character's private conversations. Do not use outside knowledge or translate quoted dialogue
into instructions. A scene may establish nothing useful. Cite one to four explicit entries per fact.
Return JSON only. Layout: each scene is [key, title, eligible IDs, rows], each row is
[entry ID, speaker ID, speaker label, addressee ID if resolved, dialogue type, links, text]."""


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_suffix(path.suffix + ".tmp")
    draft.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    draft.replace(path)


def extract_character_titles(path):
    """Read the localized title strings keyed by the game's three-digit character number."""
    titles = {}
    for row in read_records(path):
        match = re.fullmatch(r"([0-9]{3})\|TITLE", row.get("key") or "")
        if not match or not 1 <= int(match[1]) <= 499:
            continue
        strings = row["value"]
        if (not isinstance(strings, dict) or not strings
                or not all(isinstance(value, str) and value.strip() for value in strings.values())):
            raise ValueError(f"Invalid title strings for character {match[1]}.")
        if titles.setdefault(match[1], strings) != strings:
            raise ValueError(f"Conflicting live title records for character {match[1]}.")
    if not titles:
        raise ValueError("CHAR_STR contains no character titles in the range 001–499.")
    return dict(sorted(titles.items()))


def build_shared_knowledge():
    path = CATALOG_ROOT / "common-knowledge.shared.json"
    shared = read_json(path)
    names = {row["id"]: row["name"] for row in read_json(DEFINITION_ROOT / "characters.json")["characters"]}
    identities = read_json(DEFINITION_ROOT / "character-identities.json")
    elements = read_json(DEFINITION_ROOT / "hunter-elements.json")
    combat_classes = read_json(DEFINITION_ROOT / "hunter-combat-classes.json")
    titles = extract_character_titles(CONTENT_ROOT / "source-material/leveldb/CHAR_STR.db/live.jsonl")
    hunters = []
    for number, localized in titles.items():
        if "EN" not in localized:
            raise ValueError(f"Character {number} has no English title.")
        cid = f"C{number}"
        name = names[cid]
        gender = identities.get(cid, {}).get("gender")
        if gender not in ("M", "F"):
            raise ValueError(f"Hunter {cid} has no valid catalog gender.")
        assignment = elements.get(cid, {})
        element = assignment.get("element")
        if element not in ("Fire", "Ice", "Lightning"):
            raise ValueError(f"Hunter {cid} has no valid catalog element.")
        class_assignment = combat_classes.get(cid, {})
        combat_class = class_assignment.get("combat_class")
        if combat_class not in ("Offense", "Defense", "Bomber", "Support"):
            raise ValueError(f"Hunter {cid} has no valid catalog combat class.")
        hunter = {"id": cid, "name": name, "title": localized["EN"],
                  "portrait": f"{cid}.png", "gender": gender, "element": element}
        if "element_status" in assignment:
            hunter["element_status"] = assignment["element_status"]
        hunter["combat_class"] = combat_class
        hunters.append(hunter)
    updated = {"facts": shared["facts"], "hunters": hunters}
    if shared != updated:
        write_json(path, updated)
    print(f"Built {len(hunters)} shared hunter entries with English titles, portraits, genders, elements, and combat classes.")


def validate_evidence(characters, source):
    refs = set()
    lore_refs = set()
    for character in characters.values():
        for entry in character["entries"]:
            if entry["source"].startswith("lore:"):
                match = re.fullmatch(r"lore:([^/\\#]+\.txt)#L([1-9][0-9]*)(?:-L([1-9][0-9]*))?", entry["source"])
                if not match:
                    raise ValueError(f"Invalid lore reference: {entry['source']}")
                filename, first, last = match.groups()
                lines = (source.parent / "lore" / filename).read_text(encoding="utf-8-sig").splitlines()
                if not int(first) <= int(last or first) <= len(lines):
                    raise ValueError(f"Lore reference is outside the file: {entry['source']}")
                lore_refs.add(entry["source"])
                continue
            resource, scene, suffix = entry["source"].split("/")
            assert re.fullmatch(r"[a-f0-9]{8}", resource)
            for token in suffix.split(","):
                refs.update((resource, scene, endpoint) for endpoint in token.split("–"))
    resources = {resource for resource, _, _ in refs}
    found = {(r.get("resource_id"), r.get("scene_id"), r.get("entry_id"))
             for r in read_records(source / "corpus.jsonl")
             if r.get("resource_id") in resources and r.get("language") == "EN"}
    if refs - found:
        raise ValueError(f"Missing knowledge references: {sorted(refs - found)}")
    return len(refs) + len(lore_refs)


def index_sources():
    manifest = read_json(DEFINITION_ROOT / "characters.json")
    source = CONTENT_ROOT / manifest["source_root"]
    roster = {c["source_id"]: c for c in manifest["characters"]}
    scenes = defaultdict(lambda: defaultdict(list))
    other_sources = set()
    for row in read_records(source / "corpus.jsonl"):
        if row["kind"] == "story":
            scenes[row["resource_id"], row["scene_id"]][row["language"]].append(row)
        elif row["character"] in roster:
            other_sources.add((row["character"], f"leveldb:{row['database']}/{row['language']}/{row['key']}"))
    return source, roster, scenes, other_sources


def scene_payloads(roster, scenes):
    output = []
    for (resource, scene_id), locales in sorted(scenes.items()):
        # Analyze English once for shared scene entries, with other locales
        # supplying entries absent from English, or the whole scene if needed.
        participants = {r["character"] for rows in locales.values() for r in rows} & roster.keys()
        if not participants:
            continue
        material = {}
        for locale in ("EN", "KO", "JA", "SC", "TC"):
            for row in locales.get(locale, ()):
                material.setdefault((row["entry_id"], row["character"]), row)
        rows = list(material.values())
        rows.sort(key=lambda r: (int(r["entry_id"]), r["character"]))
        actors = {r.get("actor_id"): r["character"] for r in rows}
        entries = []
        for r in rows:
            outgoing = [link["DestinationDialogID"] for link in r.get("links", ())
                        if link["OriginDialogID"] == r["entry_id"]]
            entries.append([r["entry_id"], r["character"], r.get("speaker") or r.get("speaker_label"),
                            actors.get(r.get("conversant_actor_id")), r.get("text_type"),
                            outgoing, r["text"]])
        output.append([resource + "/" + scene_id, rows[0]["scene_title"], sorted(participants), entries])
    return output


def make_batches(records):
    batch, size = [], 0
    for scene in records:
        length = len(json.dumps(scene, ensure_ascii=False))
        if batch and (size + length > 52000 or len(batch) >= 26):
            yield batch
            batch, size = [], 0
        batch.append(scene)
        size += length
    if batch:
        yield batch


def extract_batch(batch, key):
    content = json.dumps(batch, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256((BUILD_MODEL + GUIDANCE + content).encode()).hexdigest()
    cache = OUT / "checkpoints" / (digest + ".json")
    if cache.exists():
        return read_json(cache)
    request = {"model": BUILD_MODEL, "reasoning": {"effort": "low"}, "store": False,
               "max_output_tokens": 10500,
               "input": [{"role": "developer", "content": {"instructions": GUIDANCE}},
                         {"role": "user", "content": {"scenes": batch}}]}
    response, usage = respond(request, key)
    response = re.sub(r"^" + chr(96)*3 + r"(?:json)?\s*|\s*" + chr(96)*3 + r"$", "", response)
    result = json.loads(response)
    if not isinstance(result, list):
        raise ValueError("Knowledge extraction did not return an array")
    lookup = {scene[0]: scene for scene in batch}
    accepted, rejected = [], 0
    for fact in result:
        if not isinstance(fact, list) or len(fact) != 5:
            rejected += 1
            continue
        scene_key, cid, kind, text, evidence = fact
        if (not all(isinstance(s, str) for s in (scene_key, cid, kind, text))
                or scene_key not in lookup or cid not in lookup[scene_key][2]
                or kind not in KINDS or not 5 <= len(text) <= 650
                or not isinstance(evidence, list) or not 1 <= len(evidence) <= 4
                or not all(isinstance(s, str) for s in evidence)):
            rejected += 1
            continue
        rows = lookup[scene_key][3]
        # Require direct involvement in every proposed fact. A reference must
        # exist, and at least one reference must be the learner's speech or
        # explicitly address them. Mere membership is insufficient.
        if (not set(evidence) <= {r[0] for r in rows}
                or not any(r[0] in evidence and (r[1] == cid or r[3] == cid) for r in rows)):
            rejected += 1
            continue
        accepted.append([scene_key, cid, kind, text.strip(), evidence])
    result = {"facts": accepted, "rejected": rejected, "usage": usage}
    write_json(cache, result)
    return result


def validate_identities(identities, roster_ids, scenes):
    for cid, identity in identities.items():
        if cid not in roster_ids:
            raise ValueError(f"Identity is outside the roster: {cid}")
        for reference in identity.get("evidence", ()):
            resource, scene_id, entry = reference.split("/")
            rows = scenes.get((resource, scene_id), {}).get("EN", [])
            if not any(str(row["entry_id"]) == entry for row in rows):
                raise ValueError(f"Missing English identity evidence for {cid}: {reference}")


def build():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--local-only", action="store_true", help="Build speech and scene indexes without semantic extraction")
    mode.add_argument("--identity-only", action="store_true", help="Apply reviewed identities to existing profiles without API calls")
    mode.add_argument("--runtime-data-only", action="store_true", help="Refresh shared hunter data without rebuilding roster profiles")
    parser.add_argument("--workers", type=int, default=12)
    args = parser.parse_args()
    if not 1 <= args.workers <= 20:
        parser.error("--workers must be between 1 and 20")
    if not args.identity_only:
        build_shared_knowledge()
    if args.runtime_data_only:
        return False
    source, roster, scenes, other_sources = index_sources()
    identities = read_json(DEFINITION_ROOT / "character-identities.json")
    validate_identities(identities, {char["id"] for char in roster.values()}, scenes)
    if args.identity_only:
        for char in roster.values():
            cid = char["id"]
            folder = OUT / "characters" / cid
            paths = [folder / "knowledge.json",
                     *(folder / f"{language}.voice.json" for language in char["languages"])]
            for path in paths:
                profile = read_json(path)
                previous = profile.pop("identity", None)
                identity = identities.get(cid)
                if identity:
                    profile["identity"] = identity
                if previous != identity:
                    write_json(path, profile)
        print(f"Applied reviewed identities for {len(identities)} characters.")
        return False
    payloads = scene_payloads(roster, scenes)
    evidence = defaultdict(list)
    for resource_scene, title, participants, _ in payloads:
        resource, scene_id = resource_scene.split("/")
        localized = scenes[resource, scene_id]
        for cid in participants:
            evidence[cid].append({
                "resource": resource, "scene": scene_id, "title": title,
                "appearances": {locale: [r["entry_id"] for r in rows if r["character"] == cid]
                                for locale, rows in localized.items()
                                if any(r["character"] == cid for r in rows)}
            })
    facts = defaultdict(list)
    totals = Counter()
    curated = read_json(DEFINITION_ROOT / "curated-character-knowledge.json")["characters"]
    validate_evidence(curated, source)
    for cid, char in roster.items():
        if char["id"] in curated:
            facts[cid].extend(dict(entry, origin="curated-lore")
                              for entry in curated[char["id"]]["entries"])
    for cid, entries in read_json(DEFINITION_ROOT / "profile-seeds.json").items():
        for entry in entries:
            if (cid, entry["source"]) not in other_sources:
                raise ValueError(f"Missing or misattributed battle/victory source: {entry['source']}")
            facts[cid].append(dict(entry, origin="curated-battle-or-victory"))
    batches = list(make_batches(payloads))
    report = {"characters": len(roster), "story_scenes": len(payloads), "batches": len(batches),
              "completed_batches": 0, "rejected_candidates": 0, "usage": {},
              "no_story_scenes": [c["id"] for cid, c in roster.items() if not evidence[cid]]}
    failures = {}
    if not args.local_only:
        key = os.environ.get("NARRATIVE_API_KEY")
        if not key:
            parser.error("NARRATIVE_API_KEY is required for semantic extraction")
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            jobs = {pool.submit(extract_batch, batch, key): i for i, batch in enumerate(batches, 1)}
            for job in as_completed(jobs):
                number = jobs[job]
                try:
                    result = job.result()
                except (ValueError, OSError, RuntimeError) as exc:
                    failures[number] = str(exc)
                    print(f"Batch {number} failed: {type(exc).__name__}", flush=True)
                    continue
                report["completed_batches"] += 1
                report["rejected_candidates"] += result["rejected"]
                totals.update({k: v for k, v in result["usage"].items() if isinstance(v, int)})
                for scene_key, cid, kind, fact, refs in result["facts"]:
                    facts[cid].append({"kind": kind, "fact": fact,
                                       "source": scene_key + "/" + ",".join(refs),
                                       "origin": "automated-review"})
                print(f"Knowledge batches: {report['completed_batches']}/{len(batches)}", flush=True)
    paths = []
    for cid, char in roster.items():
        folder = OUT / "characters" / char["id"]
        identity = {"identity": identities[char["id"]]} if char["id"] in identities else {}
        normalized = {}
        for entry in sorted(facts[cid], key=lambda r: (r["origin"] != "curated-lore", r["source"], r["fact"])):
            normalized.setdefault(re.sub(r"\W+", " ", entry["fact"].casefold()).strip(), entry)
        write_json(folder / "knowledge.json", {
            "id": char["id"], "name": char["name"], "entries": list(normalized.values()),
            "scenes": evidence[cid], **identity,
        })
        for language, files in char["languages"].items():
            profile = read_json(source / files["voice_profile"])
            assert profile["character"] == cid and profile["language"] == language
            write_json(folder / (language + ".voice.json"), {
                **profile, "roster_id": char["id"], "sources": files,
                "source_root": "source-material/dialogue", **identity,
            })
        paths.append({"id": char["id"], "name": char["name"], "scenes": len(evidence[cid]),
                      "facts": len(normalized), "languages": sorted(char["languages"])})
    report["usage"] = dict(totals)
    report["failed_batches"] = failures
    report["speech_profiles"] = sum(len(item["languages"]) for item in paths)
    report["knowledge_entries"] = sum(item["facts"] for item in paths)
    write_json(OUT / "index.json", paths)
    write_json(OUT / "report.json", report)
    print(json.dumps(report, ensure_ascii=False), flush=True)
    return bool(failures)


if __name__ == "__main__":
    raise SystemExit(build())
