"""Validate a public checkout with a disposable Docker project and synthetic data."""
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]

WRITE_STATE = """
import os
from pathlib import Path
from remembered_facts import RememberedFacts

assert os.getuid() == 10001
for path in ("/config", "/content/catalogs", "/app/profile-build/characters"):
    assert not os.access(path, os.W_OK), path
for path in ("/app/discord-config.json", "/app/source-material", "/content/source-material",
             "/app/characters.json", "/app/definitions", "/content/definitions",
             "/app/ensemble-exchanges.json", "/app/relationship-directions.json", "/app/ensemble-cast.json", "/app/common-knowledge.shared.json",
             "/app/profile-build/checkpoints", "/content/profile-build/checkpoints"):
    assert not Path(path).exists(), path
assert RememberedFacts(Path("/state/remembered-facts.sqlite3")).save("common", "Synthetic test fact.")
logs = Path("/state/scene-logs/production")
logs.mkdir(parents=True)
(logs / "smoke.txt").write_text("Synthetic test log.", encoding="utf-8")
"""

READ_STATE = """
from pathlib import Path
from remembered_facts import RememberedFacts

assert RememberedFacts(Path("/state/remembered-facts.sqlite3")).for_character("C001") == (
    ["Synthetic test fact."], [],
)
assert Path("/state/scene-logs/production/smoke.txt").read_text(encoding="utf-8") == "Synthetic test log."
"""


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data) + "\n", encoding="utf-8")


def build_fixtures(folder):
    config, profiles, content = (folder / name for name in ("config", "profiles", "content"))
    write_json(config / "discord-config.json", {
        "openai_api_key": "fixture-key",
        "discord_tokens": {"C001": "fixture-one", "C003": "fixture-two", "customer-service": "fixture-support"},
        "portrait_cdn_base_url": "https://fixture.invalid/portraits/",
        "fan_art_cdn_base_url": "https://fixture.invalid/fan-art/",
    })
    write_json(config / "common-knowledge.json", {"discord_users": {}, "facts": ["Synthetic shared lore."]})
    for cid in ("C001", "C003", "C059"):
        write_json(profiles / cid / "knowledge.json", {"id": cid, "entries": []})
    for cid in ("C001", "C003"):
        write_json(profiles / cid / "EN.voice.json", {
            "roster_id": cid, "character_direction": "Speak plainly.",
        })
        write_json(profiles / cid / "speech-directions.json", {"EN": {"direction": "Use short sentences."}})
    write_json(content / "catalogs" / "common-knowledge.shared.json", {
        "facts": [], "hunters": [
            {"id": cid, "name": name, "title": "Synthetic", "portrait": f"{cid}.png",
             "gender": gender, "element": "Ice", "combat_class": "Defense"}
            for cid, name, gender in (("C001", "Lantern", "M"), ("C003", "Nene", "F"))
        ],
    })
    write_json(content / "catalogs" / "ensemble-cast.json", {})
    write_json(content / "catalogs" / "relationship-directions.json", {})
    write_json(content / "catalogs" / "ensemble-exchanges.json", {})
    write_json(content / "catalogs" / "official-portrait-alternates.json", [
        {"id": "C001A", "hunter_id": "C001", "visual_details": "A synthetic blue hat."},
    ])
    write_json(content / "catalogs" / "fan-art.json", [
        {"id": "FA001", "title": "Synthetic drawing", "filename": "fan-000000000000000000000000.png", "tags": []},
    ])
    write_json(content / "catalogs" / "attack-videos.json", {
        "videos": [{"hunter_id": "C003", "video_id": "___________", "title": "Synthetic video record"}],
    })
    return config, profiles, content


def main():
    project = "blustone-smoke-" + uuid4().hex[:12]
    with TemporaryDirectory(prefix=".docker-smoke-", dir=ROOT) as temp:
        folder = Path(temp)
        config, profiles, content = build_fixtures(folder)
        overrides = folder / "compose-smoke.json"
        write_json(overrides, {"services": {"bot": {"image": f"{project}:test", "network_mode": "none"}}})
        compose = ["docker", "compose", "-f", str(ROOT / "compose.yaml"), "-f", str(overrides), "-p", project]
        env = {**os.environ, "BLUSTONE_CONFIG_DIR": str(config), "BLUSTONE_PROFILES_DIR": str(profiles),
               "BLUSTONE_CONTENT_DIR": str(content)}
        try:
            subprocess.run([*compose, "config", "--quiet"], cwd=ROOT, env=env, check=True)
            subprocess.run([*compose, "build"], cwd=ROOT, env=env, check=True)
            for mode in ([], ["serve"], ["serve", "--with-workers"], ["worker"]):
                subprocess.run([*compose, "run", "--rm", "bot", *mode, "--check"], cwd=ROOT, env=env, check=True)
            for program in (WRITE_STATE, READ_STATE):
                subprocess.run([*compose, "run", "--rm", "--entrypoint", "python", "bot", "-c", program],
                               cwd=ROOT, env=env, check=True)
        finally:
            subprocess.run([*compose, "down", "--volumes", "--rmi", "all"], cwd=ROOT, env=env, check=True)
    print("Docker smoke test passed. Synthetic configuration, read-only mounts, and persistent state verified.")


if __name__ == "__main__":
    main()
