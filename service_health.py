"""Read and describe the public Blustone service-health report."""

import asyncio
from datetime import datetime, timezone
import json
import re
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener


STATUS_PAGE = "https://status.vshower.com/"
REPORT_URLS = (
    STATUS_PAGE + "status.json",
    "https://vshowerstorage.z13.web.core.windows.net/service-health/status.json",
)
REPORT_LIMIT = 1024 * 1024
# Matches targetDate in the deployed maintenance shim.
ORIGINAL_SHUTDOWN = datetime(2023, 7, 7, tzinfo=timezone.utc)
SERVICE_ROLES = {
    "PlatformV": "Manages player accounts and sign-in, and maintains the game-world registry used for discovery.",
    "Transport": "Receives encrypted requests from the game client, manages transport sessions, "
                 "and forwards requests to PlatformV or the appropriate game backend.",
    "Chat": "Runs Natara's customer-service replies and the Blustone character bots on Discord.",
    "World catalog": "PlatformV's list of game worlds and their reported availability.",
    "Game worlds": "Run gameplay for their respective worlds. Their public status comes from the PlatformV catalog.",
}
UNKNOWN_REPORT = "⚪ **Service status** — Unknown\n\nI couldn't verify the latest public report."
UNKNOWN = f"{UNKNOWN_REPORT}\n\n[Status page](<{STATUS_PAGE}>)"
STATUS_QUESTION = re.compile(
    r"\b(?:status|health|outages?|offline|online|operational|down|maintenance|working|up|doing|available|open)\b", re.I,
)
STATUS_SUBJECT = re.compile(
    r"\b(?:services?|servers?|worlds?|platform[- ]?v|pv|transport|blustone|game|chat)\b", re.I,
)


def asks_service_health(text):
    text = re.sub(r"<@!?\d+>", "", text).strip().casefold()
    return (text.rstrip("?! .") in {"status", "health", "any outages", "is it down", "is it up"}
            or bool(STATUS_QUESTION.search(text) and STATUS_SUBJECT.search(text)))


def valid_page_url(value):
    if not isinstance(value, str) or any(ord(char) < 33 or char in "<>\\" for char in value):
        return False
    try:
        url = urlsplit(value)
        return url.scheme in ("https", "http") and bool(url.hostname) and url.username is None
    except ValueError:
        return False


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_report():
    opener = build_opener(NoRedirects())
    for url in REPORT_URLS:
        try:
            with opener.open(url, timeout=5) as response:
                if response.status != 200:
                    continue
                data = response.read(REPORT_LIMIT + 1)
            if len(data) <= REPORT_LIMIT:
                report = json.loads(data)
                if (isinstance(report, dict) and type(report.get("schema_version")) is int
                        and report["schema_version"] == 1 and fresh_time(report.get("generated_at"))):
                    return report
        except (URLError, OSError, ValueError, RecursionError):
            continue
    return None


def fresh_time(value, now=None):
    if not isinstance(value, str):
        return None
    try:
        checked = datetime.fromisoformat(value)
        if checked.tzinfo is None:
            return None
        age = ((now or datetime.now(timezone.utc)) - checked).total_seconds()
        return checked.astimezone(timezone.utc) if -60 <= age <= 180 else None
    except (ValueError, OverflowError):
        return None


def discord_timestamp(value, style="F"):
    return f"<t:{int(value.timestamp())}:{style}>"


def describe(report, *, now=None, status_page_url=STATUS_PAGE):
    now = now or datetime.now(timezone.utc)
    status_link = f"[Status page](<{status_page_url}>)"
    generated = fresh_time(report.get("generated_at"), now) if report is not None else None
    if generated is None:
        return f"{UNKNOWN_REPORT}\n\n{status_link}"

    def observed(record, states):
        if not fresh_time(record.get("checked_at"), now):
            return "⚪", "Unknown"
        state = record.get("state")
        return states.get(state, ("⚪", "Unknown")) if isinstance(state, str) else ("⚪", "Unknown")

    def row(name, indicator):
        icon, status = indicator
        return f"{icon} **{name}** — {status}"

    services = report.get("services")
    services = {item["id"]: item for item in services
                if isinstance(item, dict) and isinstance(item.get("id"), str)} if isinstance(services, list) else {}
    states = {"operational": ("🟢", "Operational"), "unavailable": ("🔴", "Unavailable"),
              "not_configured": ("⚫", "Not configured")}
    lines = [f"Here's the latest status I can verify as of {discord_timestamp(generated)}.", ""]
    for key, name in (("pv", "PlatformV"), ("transport", "Transport"), ("chat", "Chat")):
        lines.append(row(name, observed(services.get(key, {}), states)))
    catalog = report.get("catalog")
    if isinstance(catalog, dict) and fresh_time(catalog.get("checked_at"), now) and catalog.get("state") == "available":
        if catalog.get("platform_maintenance") is True:
            lines.append("🟡 **Platform** — Planned maintenance")
        worlds = report.get("game_servers")
        if isinstance(worlds, list):
            world_states = {"operational": ("🟢", "Available"),
                            "maintenance": ("🟡", "Maintenance or readiness issue")}
            worlds = [item for item in worlds if isinstance(item, dict) and item.get("source") == "pv_catalog"
                      and type(item.get("id")) is int and item["id"] > 0]
            for world in worlds[:9]:
                name = world.get("name")
                name = "".join(c for c in name[:70] if c.isalnum() or c in " -'") if isinstance(name, str) else ""
                lines.append(row(f"{name.strip() or 'World'} (#{world['id']})", observed(world, world_states)))
            if not worlds:
                lines.append("No worlds are listed in the current catalog.")
            elif len(worlds) > 9:
                lines.append("See the status page for the remaining worlds.")
        else:
            lines.append(row("World availability", ("⚪", "Unknown")))
    else:
        lines.append(row("World availability", observed(catalog if isinstance(catalog, dict) else {}, states)))
    return "\n".join((*lines, "", status_link))


def platform_observation(report, now=None):
    """Only fresh explicit signals can open or close a platform incident."""
    if not isinstance(report, dict) or not fresh_time(report.get("generated_at"), now):
        return None
    services = report.get("services")
    catalog = report.get("catalog")
    signals = {}
    if isinstance(catalog, dict) and catalog.get("state") == "available":
        stamp = fresh_time(catalog.get("checked_at"), now)
        planned = catalog.get("platform_maintenance")
        if stamp and type(planned) is bool:
            signals["planned"] = (planned, stamp.timestamp())
    if isinstance(services, list):
        for row in services:
            if not isinstance(row, dict) or row.get("id") not in ("pv", "transport"):
                continue
            stamp = fresh_time(row.get("checked_at"), now)
            if stamp and row.get("state") in ("operational", "unavailable"):
                signals[row["id"]] = (row["state"] == "unavailable", stamp.timestamp())
    failed = [stamp for down, stamp in signals.values() if down]
    if failed:
        planned = signals.get("planned", (False,))[0]
        return ("platform_maintenance_started" if planned else "platform_unavailable", max(failed))
    if len(signals) == 3:
        return "platform_maintenance_completed", min(stamp for _, stamp in signals.values())
    return None


class ServiceHealth:
    def __init__(self, status_page_url=STATUS_PAGE):
        self.report = None
        self.on_report = None
        self.status_page_url = status_page_url

    async def poll(self):
        while True:
            self.report = await asyncio.to_thread(fetch_report)
            if self.on_report:
                await self.on_report(self.report)
            await asyncio.sleep(60)

    def status(self):
        return describe(self.report, status_page_url=self.status_page_url)
