"""Two checks that go THROUGH the MCP portal, the way a real client does. Standard library only.

    probe.py portal   PHX-32. Calls one cheap read tool behind each tunnel and records success and
                      latency. Every MCP consumer depends on this chain (Cloudflare's portal, the tunnel
                      to mozart, the tunnel to dalza), and only the last process in it is visible from
                      mozart. Two 502s were seen with both hosts healthy.

    probe.py rollup   PHX-33. Reads the weekly nutrition notes and reports the oldest finished day that
                      the Nightly Nutrition Rollup (a Claude Cowork task on dalza, 01:15 local) has not
                      written. It judges the note, not the task, so it sees a run that never started,
                      one that failed half way, and a gap left behind after the task recovered.

They share this file and nothing else: separate containers, metrics, `service` labels and alerts. The
portal probe must not depend on anything nutrition-related.

Both loop on their own instead of running under Ofelia, and write a .prom file atomically. Each round
that reaches a verdict rewrites the file. If the process dies the file goes stale, and the generic
TextfileCollectorStale rule reports it.

Credentials are a Cloudflare Access service token, from MCP_PORTAL_CLIENT_ID and
MCP_PORTAL_CLIENT_SECRET. Neither is ever logged. Without them both checks publish `configured 0` and
judge nothing.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

URL = os.environ.get("MCP_PORTAL_URL", "https://mcp.stevenc4.com/mcp")
OUT_DIR = os.environ.get("OUT_DIR", "/textfile_collector")
SOURCE = os.environ.get("PROBE_SOURCE", "live")     # anything else marks the series as a drill
INTERVAL_S = int(os.environ.get("PROBE_INTERVAL", "300"))
TIMEOUT_S = int(os.environ.get("PROBE_TIMEOUT", "30"))
HOME_TZ = ZoneInfo("America/Denver")            # the rollup's own idea of "yesterday"

# One cheap, side-effect-free tool behind each tunnel: (server, tool, arguments).
LEGS = {
    "mozart": ("unifi-network-mcp", "health_check", {}),
    "dalza": ("obsidian-personal-mcp", "vault_list", {"path": "Nutrition"}),
}

# "Is the internet up?", asked of two operators that are not the portal's, so an ISP outage does not
# page as an MCP outage. Either answer is enough.
WAN_URLS = os.environ.get(
    "WAN_URLS", "https://www.google.com/generate_204 https://detectportal.firefox.com/success.txt"
).split()


class PortalError(Exception):
    """The portal, or something behind it, did not answer correctly."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Access answers a bad token with a redirect to its login page. Following it would turn an auth
    failure into a 200, and would send the token to wherever it points."""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(NoRedirect)


def log(message: str) -> None:
    print(f"{datetime.now(HOME_TZ):%Y-%m-%d %H:%M:%S} {message}", file=sys.stderr, flush=True)


def credentials() -> tuple[str, str] | None:
    pair = tuple(os.environ.get(f"MCP_PORTAL_CLIENT_{k}", "").strip() for k in ("ID", "SECRET"))
    return pair if all(pair) else None


class Portal:
    """A minimal MCP client over streamable HTTP. One instance is one session."""

    def __init__(self, url: str, creds: tuple[str, str]):
        self.url = url
        self.headers = {
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
            "user-agent": "mcp-portal-probe",       # Cloudflare rejects urllib's default agent
            "CF-Access-Client-Id": creds[0],
            "CF-Access-Client-Secret": creds[1],
        }
        self.next_id = 0
        started = self._call("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "mcp-portal-probe", "version": "1"},
        })
        self.headers["mcp-protocol-version"] = started.get("protocolVersion", "2025-06-18")
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools = self._call("tools/list", {}).get("tools", [])
        self.code_mode = next(
            (t["name"] for t in tools if t.get("name", "").endswith("codemode_execute")), None)

    def _post(self, message: dict) -> tuple[str, str]:
        request = urllib.request.Request(
            self.url, json.dumps(message).encode(), self.headers, method="POST")
        try:
            with _OPENER.open(request, timeout=TIMEOUT_S) as response:
                session = response.headers.get("mcp-session-id")
                if session:
                    self.headers["mcp-session-id"] = session
                return response.headers.get("content-type", ""), response.read().decode()
        except urllib.error.HTTPError as exc:
            raise PortalError(f"HTTP {exc.code}") from None
        except (OSError, ValueError) as exc:
            raise PortalError(type(exc).__name__) from None

    def _call(self, method: str, params: dict) -> dict:
        self.next_id += 1
        kind, body = self._post(
            {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params})
        for reply in _messages(kind, body):
            if reply.get("id") != self.next_id:
                continue
            if "error" in reply:
                raise PortalError(f"{method}: {str(reply['error'].get('message'))[:200]}")
            return reply.get("result") or {}
        raise PortalError(f"{method}: no reply in the response")

    def tool(self, server: str, tool: str, arguments: dict, pick: str = "r") -> list[str]:
        """Call one upstream tool and return the text it sent back.

        The portal may hide upstream tools behind a "code mode" tool that runs a script. Then the same
        call is made from inside one, and `pick` is the JavaScript that reduces its result `r`. The
        portal cuts long replies short, so a caller expecting one must reduce it there.
        """
        if self.code_mode:
            name = re.sub(r"\W", "_", f"{server}_{tool}")
            code = ("/* @codemode unwrap-mcp-results */ async () => { "
                    f"const r = await codemode.{name}({json.dumps(arguments)}); return {pick}; }}")
            result = self._call("tools/call", {"name": self.code_mode, "arguments": {"code": code}})
        else:
            result = self._call("tools/call", {"name": f"{server}_{tool}", "arguments": arguments})
        texts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
        if result.get("isError"):
            raise PortalError(f"{server}_{tool}: {' '.join(texts)[:200]}")
        if not any(texts):
            raise PortalError(f"{server}_{tool}: empty result")
        if any("--- TRUNCATED ---" in t[-300:] for t in texts):
            raise PortalError(f"{server}_{tool}: the portal cut the reply short")
        return texts


def _messages(kind: str, body: str) -> list[dict]:
    """JSON-RPC messages from a plain JSON body or a server-sent event stream."""
    chunks = [body]
    if "event-stream" in kind:
        chunks = ["\n".join(line[5:].lstrip() for line in event.splitlines() if line.startswith("data:"))
                  for event in re.split(r"\r?\n\r?\n", body)]
    out: list[dict] = []
    for chunk in filter(None, chunks):
        try:
            parsed = json.loads(chunk)
        except ValueError:
            raise PortalError("the reply was not JSON") from None
        out += [m for m in (parsed if isinstance(parsed, list) else [parsed]) if isinstance(m, dict)]
    return out


def wan_up() -> bool:
    for url in WAN_URLS:
        try:
            request = urllib.request.Request(url, headers={"user-agent": "mcp-portal-probe"})
            with urllib.request.urlopen(request, timeout=10) as response:
                if response.status < 400:
                    return True
        except OSError:
            continue
    return False


# --- publishing -----------------------------------------------------------------------------------

class Metrics:
    def __init__(self, service: str):
        self.service = service
        self.lines: list[str] = []
        self.seen: set[str] = set()

    def add(self, name: str, help_text: str, value: float, **labels: str) -> None:
        if name not in self.seen:
            self.seen.add(name)
            self.lines += [f"# HELP {name} {help_text}", f"# TYPE {name} gauge"]
        pairs = ",".join(f'{k}="{v}"' for k, v in {"service": self.service, **labels, "source": SOURCE}.items())
        self.lines.append(f"{name}{{{pairs}}} {value:.3f}")

    def write(self, filename: str) -> None:
        fd, tmp = tempfile.mkstemp(dir=OUT_DIR, prefix=filename, suffix=".tmp")
        with os.fdopen(fd, "w") as handle:
            handle.write("\n".join(self.lines) + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, os.path.join(OUT_DIR, filename))


# --- PHX-32: the portal ---------------------------------------------------------------------------

def check_portal(last_success: dict[str, float]) -> Metrics:
    metrics = Metrics("mcp")
    creds = credentials()
    metrics.add("mcp_portal_probe_configured", "1 when the probe has a portal credential.",
                1 if creds else 0)
    if creds is None:
        log("portal: no credential configured, nothing probed")
        return metrics

    portal, reason = None, ""
    try:
        portal = Portal(URL, creds)
    except PortalError as exc:
        reason = f"session: {exc}"
    failed = False
    for leg, call in LEGS.items():
        began, error = time.monotonic(), reason
        if portal:
            try:
                portal.tool(*call)
            except PortalError as exc:
                error = str(exc)
        took = time.monotonic() - began
        log(f"portal: {leg} {'FAILED ' + error if error else 'ok'} in {took:.2f}s")
        failed = failed or bool(error)
        metrics.add("mcp_portal_probe_success", "1 when a tool call through the portal succeeded.",
                    0 if error else 1, leg=leg)
        if not error:
            last_success[leg] = time.time()
            metrics.add("mcp_portal_probe_duration_seconds",
                        "How long the tool call took. Omitted on failure.", took, leg=leg)
        if leg in last_success:
            metrics.add("mcp_portal_probe_last_success_timestamp_seconds",
                        "Unix time of the last successful tool call.", last_success[leg], leg=leg)
    # A successful call already proves the WAN is up.
    metrics.add("mcp_portal_probe_wan_up", "1 when the internet is reachable apart from the portal.",
                1 if not failed or wan_up() else 0)
    return metrics


# --- PHX-33: the nightly rollup -------------------------------------------------------------------

def recorded_days(note: str) -> set[str]:
    """The dates that have their own heading under `## Daily Results`. A day with no food log still
    gets a heading, so an unlogged day counts as recorded."""
    days, inside = set(), False
    for line in note.splitlines():
        if re.match(r"#{1,2} ", line):
            inside = line.strip() == "## Daily Results"
        elif inside and (found := re.match(r"### .*?(\d{4}-\d{2}-\d{2})", line)):
            days.add(found.group(1))
    return days


def expected_days(today: date) -> dict[str, list[date]]:
    """Weekly note name -> its finished days, for last week and this one. Weeks start on Sunday."""
    sunday = today - timedelta(days=(today.weekday() + 1) % 7)
    out: dict[str, list[date]] = {}
    day = sunday - timedelta(days=7)
    while day < today:
        start = day - timedelta(days=(day.weekday() + 1) % 7)
        out.setdefault(start.isoformat(), []).append(day)
        day += timedelta(days=1)
    return out


def _strings(value) -> list[str]:
    """Every string in a decoded reply, looking inside strings that are themselves JSON."""
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except ValueError:
            return [value]
        return _strings(decoded) if isinstance(decoded, (dict, list, str)) else [value]
    if isinstance(value, dict):
        value = list(value.values())
    return [s for item in value for s in _strings(item)] if isinstance(value, list) else []


# A real weekly note is longer than the portal will return, and only its headings matter here.
HEADINGS = r'r.content.split("\n").filter(l => l.startsWith("#")).join("\n")'


def read_note(portal: Portal, name: str) -> str:
    """A weekly note's headings (or its whole text), or "" if there is no such note."""
    path = f"Nutrition/Weekly/{name}.md"
    try:
        texts = portal.tool("obsidian-personal-mcp", "vault_read", {"path": path}, HEADINGS)
    except PortalError as exc:
        if "file not found" in str(exc).lower():     # not "tool not found", which is a portal fault
            return ""
        raise
    strings = [s for text in texts for s in _strings(text)]
    note = next((s for s in strings if "## Daily Results" in s), None)
    if note is None:
        if any("file not found" in s.lower() for s in strings):
            return ""
        raise PortalError(f"{path} came back without a Daily Results section")
    return note


def missing_days(portal: Portal, today: date) -> list[date]:
    out: list[date] = []
    for name, days in expected_days(today).items():
        have = recorded_days(read_note(portal, name))
        out += [d for d in days if d.isoformat() not in have]
    return sorted(out)


def check_rollup(state: dict[str, float]) -> Metrics | None:
    """None when the notes could not be read: the old file stays, and its check time ages."""
    metrics = Metrics("nutrition-rollup")
    creds = credentials()
    if creds is None:
        log("rollup: no credential configured, nothing checked")
        return None
    try:
        missing = missing_days(Portal(URL, creds), datetime.now(HOME_TZ).date())
    except PortalError as exc:
        log(f"rollup: could not read the notes: {exc}")
        return None
    log(f"rollup: missing days: {', '.join(map(str, missing)) or 'none'}")
    metrics.add("nutrition_rollup_missing_days",
                "Finished days, this week and last, with no entry in the weekly note.", len(missing))
    if missing:
        after = missing[0] + timedelta(days=1)
        ended = datetime(after.year, after.month, after.day, tzinfo=HOME_TZ).timestamp()
        metrics.add("nutrition_rollup_oldest_missing_day_end_timestamp_seconds",
                    "Unix time the oldest missing day ended. Omitted when none is missing.", ended)
    metrics.add("nutrition_rollup_check_last_success_timestamp_seconds",
                "Unix time the weekly notes were last read.", time.time())
    return metrics


CHECKS = {
    "portal": (check_portal, "mcp_portal_probe.prom"),
    "rollup": (check_rollup, "nutrition_rollup.prom"),
}


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in CHECKS:
        print(__doc__, file=sys.stderr)
        return 2
    check, filename = CHECKS[argv[0]]
    filename = os.environ.get("OUT_NAME", filename)
    state: dict[str, float] = {}
    while True:
        metrics = check(state)
        if metrics:
            metrics.write(filename)
        if "--once" in argv:
            return 0
        time.sleep(INTERVAL_S)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
