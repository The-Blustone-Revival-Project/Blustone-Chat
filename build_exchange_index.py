"""Compile directly linked acting examples offline. No model or network calls."""
import argparse
from collections import Counter
import re

from build_relationships import exchanges, DEST
from build_profiles import write_json
from content_paths import DEFINITION_ROOT, CONTENT_ROOT
from exchange_examples import terms
from model_client import read_json, read_records

INDEX = DEST.with_name("ensemble-exchanges.json")


def clean(text):
    text = " ".join(text.replace("%user_name%", "Captain").split())
    if len(text) <= 160 and re.search("[a-zA-Z]", text) and not re.search(r"[<>{}\[\]%]|https?://|@", text):
        return text


def compile_index(groups, notes, names):
    result = {}
    frequency = Counter()
    for (left, right), rows in sorted(groups.items()):
        if right not in notes.get(left, {}) or left not in notes.get(right, {}):
            continue
        lookup = {ref: (owner, clean(text)) for ref, owner, text, _ in rows}
        seen = set()
        for ref, owner, _, links in rows:
            start = lookup[ref][1]
            for link in links:
                peer, reply = lookup.get(link, (None, None))
                key = (owner, start, reply)
                if not start or not reply or owner == peer or key in seen:
                    continue
                seen.add(key)
                words = (terms(start) | terms(reply)) - names
                frequency.update(words)
                result.setdefault(left, {}).setdefault(right, []).append(
                    dict(first=owner, lines=[start, reply], refs=[ref, link], terms=sorted(words)))
    # Common dialogue filler should never retrieve a scene by itself.
    ceiling = max(5, sum(len(rows) for pairs in result.values() for rows in pairs.values()) // 100)
    for pairs in result.values():
        for rows in pairs.values():
            for row in rows:
                row["terms"] = [word for word in row["terms"] if frequency[word] <= ceiling]
            rows[:] = [row for row in rows if row["terms"]]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    roster = read_json(DEFINITION_ROOT / "characters.json")
    corpus = read_records(CONTENT_ROOT / roster["source_root"] / "corpus.jsonl")
    names = set().union(*(terms(row["name"]) for row in roster["characters"]))
    index = compile_index(exchanges(corpus, roster["characters"]), read_json(DEST), names)
    if args.verify:
        if read_json(INDEX) != index:
            raise SystemExit("Rebuild the private exchange index.")
    else:
        write_json(INDEX, index)
    print(sum(len(rows) for pairs in index.values() for rows in pairs.values()), "exchanges")


if __name__ == "__main__":
    main()
