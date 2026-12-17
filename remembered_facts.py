"""Persist explicitly authorized lore independently of generated profiles."""
import re
import sqlite3
from contextlib import closing


def parse_remember(content):
    match = re.match(r"^<@!?(\d+)>\s+!remember(?:\s+(.*))?$", content.strip(), re.DOTALL)
    if not match:
        return None
    parts = (match[2] or "").split(maxsplit=1)
    scope = parts[0].casefold() if parts else ""
    fact = parts[1] if len(parts) == 2 else ""
    return int(match[1]), scope, fact


def remember_reply(store, administrators, handle, cid, scope, fact, *, id_authorized=False):
    if not id_authorized and handle.casefold() not in administrators:
        return "Only configured administrators can save facts."
    if scope not in {"common", "character"} or not 1 <= len(fact.strip()) <= 1000:
        return "Use `!remember common <fact>` or `!remember character <fact>` after tagging me. Facts must be 1–1,000 characters."
    saved = store.save("common" if scope == "common" else cid, fact.strip())
    if not saved:
        return "That fact is already saved."
    return "Saved as common knowledge." if scope == "common" else "Saved to this character’s knowledge."


class RememberedFacts:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS facts (
                scope TEXT NOT NULL, fact TEXT NOT NULL, UNIQUE (scope, fact))""")

    def save(self, scope, fact):
        with closing(sqlite3.connect(self.path)) as db, db:
            cursor = db.execute("INSERT OR IGNORE INTO facts VALUES (?, ?)", (scope, fact))
            return cursor.rowcount == 1

    def for_character(self, cid):
        common, personal = [], []
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT scope, fact FROM facts WHERE scope IN (?, ?) ORDER BY rowid",
                              ("common", cid))
            for scope, fact in rows:
                (common if scope == "common" else personal).append(fact)
        return common, personal
