"""Compile cast-specific direction and relationship references without model calls."""
from collections import defaultdict
import json
import re

from build_profiles import OUT
from content_paths import CONTENT_ROOT
from hunter_variants import VARIANTS
from model_client import COMEDY, ROOT, read_json, read_records


def dialogue_index(rows, roster):
    ids = {r["source_id"]: r["id"] for r in roster}
    speakers, neighbors = {}, defaultdict(set)
    for row in rows:
        if (row["language"], row["kind"], row.get("text_type")) != ("EN", "story", "speech"):
            continue
        scene = f"{row['resource_id']}/{row['scene_id']}/"
        ref = scene + row["entry_id"]
        speakers[ref] = ids.get(row["character"])
        for link in row.get("links", []):
            if (link["OriginDialogID"] == row["entry_id"]
                    and link.get("IsConnector", "false").lower() != "true"):
                other = scene + link["DestinationDialogID"]
                neighbors[ref].add(other)
                neighbors[other].add(ref)
    return speakers, neighbors


def partners(cid, entry, names, speakers, neighbors):
    """Require an attributed exchange and an explicit name in the owner's note."""
    if entry["kind"] != "relationship":
        return set()
    match = re.fullmatch(r"([^/]+/[^/]+/)([0-9,]+)", entry["source"])
    if not match:
        return set()
    refs = {match[1] + number for number in match[2].split(",")}
    candidates = {speakers.get(other) for ref in refs if speakers.get(ref) == cid
                  for other in neighbors.get(ref, ())}
    return {peer for peer in candidates if peer and peer != cid
            and re.search(r"\b" + re.escape(names[peer]) + r"\b", entry["fact"], re.I)}


def main():
    manifest = read_json(ROOT / "characters.json")
    roster = manifest["characters"]
    names = {r["id"]: r["name"] for r in roster}
    speakers, neighbors = dialogue_index(read_records(CONTENT_ROOT / manifest["source_root"] / "corpus.jsonl"), roster)
    result = {}
    for cid in sorted(names):
        actor = {}
        if cid in COMEDY:
            actor["direction"] = COMEDY[cid]["approach"]
        elif (OUT / "comedy" / (cid + ".json")).is_file():
            draft = read_json(OUT / "comedy" / (cid + ".json"))
            if draft["id"] != cid:
                raise ValueError(f"Comedy profile mismatch for {cid}")
            refs = [item["ref"] for item in draft["evidence"] if speakers.get(item["ref"]) == cid]
            if draft["confidence"] == "supported" and len({r.rsplit("/", 1)[0] for r in refs}) >= 2:
                actor.update(direction=draft["approach"], evidence=refs)
        pairs = defaultdict(list)
        knowledge = read_json(OUT / "characters" / cid / "knowledge.json")
        if knowledge["id"] != cid:
            raise ValueError(f"Knowledge profile mismatch for {cid}")
        for entry in knowledge["entries"]:
            for peer in sorted(partners(cid, entry, names, speakers, neighbors)):
                pairs[VARIANTS.get(peer, peer)].append(entry["source"])
        if pairs:
            actor["partners"] = dict(sorted(pairs.items()))
        if actor:
            result[cid] = actor
    if not any("partners" in actor for actor in result.values()):
        raise ValueError("No relationships found. Check the corpus and semantic knowledge build.")
    (ROOT / "ensemble-cast.json").write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(sum("direction" in a for a in result.values()), "directions,",
          sum(len(a.get("partners", {})) for a in result.values()), "directed pairings")


if __name__ == "__main__":
    main()
