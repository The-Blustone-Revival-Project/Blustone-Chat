"""Select short, topical acting examples from the private English dialogue index."""
from collections import Counter
from itertools import combinations
import re

from hunter_variants import VARIANTS

STOP = set("""about after again also always another anything because before being better
behind left trouble pretty show ready help much ever very
both could doing doesn even every first friend friends going good great have
hello here know just like look make maybe never nothing only other please really right
said should someone something still take tell thank thanks that their them then there
these they thing think this those through time today want were what when where which
while will with would your yourself""".split())


def terms(text):
    return set(re.findall(r"[a-z]{4,}", text.lower())) - STOP


def examples(cast, addressed, spoken):
    latest = next((row["text"] for row in reversed(spoken)
                   if row.get("addressed") and not row.get("earlier")), "")
    query = terms(latest)
    counts = Counter(VARIANTS.get(cid, cid) for cid in cast)
    active = {}
    sources = set()
    for cid, actor in cast.items():
        query -= terms(actor["name"])
        base = VARIANTS.get(cid, cid)
        if counts[base] == 1:
            active[base] = cid
        for fact in actor["knowledge"]:
            scene, _, ids = fact.get("source", "").rpartition("/")
            sources.update(f"{scene}/{i}" for i in ids.split(","))
    if not query:
        return []

    ranked = []
    for left, right in combinations(sorted(active), 2):
        actor = cast[active[left]]
        for entry in actor.get("exchanges", {}).get(right, ()):
            hits = query.intersection(entry["terms"])
            if not hits or sources.intersection(entry["refs"]):
                continue
            if len(hits) == 1 and max(map(len, hits)) < 5:
                continue
            ids = (active[left], active[right])
            if entry["first"] == right:
                ids = ids[::-1]
            score = (len(hits), addressed in ids, -sum(map(len, entry["lines"])))
            ranked.append((score, entry, ids))

    result, scenes, seen = [], set(), set()
    budget = 500
    for _, entry, ids in sorted(ranked, key=lambda item: item[0], reverse=True):
        scene = entry["refs"][0].rsplit("/", 1)[0]
        size = sum(map(len, entry["lines"]))
        if scene in scenes or size > budget or seen.intersection(entry["lines"]):
            continue
        result.append([{"speaker": cid, "text": line} for cid, line in zip(ids, entry["lines"])])
        scenes.add(scene)
        seen.update(entry["lines"])
        budget -= size
        if len(result) == 2:
            break
    return result
