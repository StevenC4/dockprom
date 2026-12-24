"""Drives probe.py against a fake portal over real HTTP, in both of the portal's modes."""

import json
import threading
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import probe

NOTE = """# Week
Text that mentions `## Daily Results` in passing.
### Sat 2026-01-01

## Daily Results
### Sun 2026-12-20
#### Detail 2026-12-25
### Monday 2026-12-21
*Unlogged.*

## Running Tally
### Tue 2026-12-22
"""


class Fake:
    """`tools` maps "server_tool" to the text it returns, or to an Exception for an error result."""

    def __init__(self, tools, code_mode=True, status=200, sse=True):
        self.tools, self.code_mode, self.status, self.sse = tools, code_mode, status, sse
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                message = json.loads(self.rfile.read(int(self.headers["content-length"])))
                fake.requests.append((message, dict(self.headers)))
                if fake.status != 200:
                    self.send_response(fake.status)
                    self.send_header("location", "/login")
                    self.end_headers()
                    return
                if "id" not in message:
                    self.send_response(202)
                    self.end_headers()
                    return
                body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": fake.answer(message)})
                self.send_response(200)
                self.send_header("mcp-session-id", "s1")
                self.send_header("content-type", "text/event-stream" if fake.sse else "application/json")
                self.end_headers()
                self.wfile.write((f"event: message\ndata: {body}\n\n" if fake.sse else body).encode())

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/mcp"

    def answer(self, message):
        if message["method"] == "initialize":
            return {"protocolVersion": "2025-06-18"}
        if message["method"] == "tools/list":
            return {"tools": [{"name": "portal_codemode_execute"}] if self.code_mode else []}
        name, args = message["params"]["name"], message["params"]["arguments"]
        for tool, text in self.tools.items():
            needle = tool.replace("-", "_") + "(" if self.code_mode else tool
            if needle in (args["code"] if self.code_mode else name):
                text = text(json.dumps(args)) if callable(text) else text
                if isinstance(text, Exception):
                    return {"isError": True, "content": [{"type": "text", "text": str(text)}]}
                return {"content": [{"type": "text", "text": text}]}
        return {"isError": True, "content": [{"type": "text", "text": "unknown tool"}]}


GOOD = {"unifi-network-mcp_health_check": '{"status":"healthy"}',
        "obsidian-personal-mcp_vault_list": '["Weekly/"]'}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("MCP_PORTAL_CLIENT_ID", "id")
    monkeypatch.setenv("MCP_PORTAL_CLIENT_SECRET", "not-a-real-secret")
    monkeypatch.setattr(probe, "wan_up", lambda: True)


def run(monkeypatch, fake, state=None):
    monkeypatch.setattr(probe, "URL", fake.url)
    return "\n".join(probe.check_portal({} if state is None else state).lines)


@pytest.mark.parametrize("code_mode", [True, False])
@pytest.mark.parametrize("sse", [True, False])
def test_both_legs_healthy(monkeypatch, code_mode, sse):
    fake = Fake(GOOD, code_mode, sse=sse)
    text = run(monkeypatch, fake)
    assert 'mcp_portal_probe_success{service="mcp",leg="mozart",source="live"} 1' in text
    assert 'mcp_portal_probe_success{service="mcp",leg="dalza",source="live"} 1' in text
    last = {k.lower(): v for k, v in fake.requests[-1][1].items()}
    assert last["mcp-session-id"] == "s1" and last["cf-access-client-id"] == "id"


def test_one_dead_tunnel_does_not_condemn_the_other(monkeypatch):
    text = run(monkeypatch, Fake({**GOOD, "obsidian-personal-mcp_vault_list": RuntimeError("502")}))
    assert 'mcp_portal_probe_success{service="mcp",leg="mozart",source="live"} 1' in text
    assert 'mcp_portal_probe_success{service="mcp",leg="dalza",source="live"} 0' in text


@pytest.mark.parametrize("status", [302, 401, 502])
def test_a_refused_session_fails_both_legs(monkeypatch, status):
    """302 is Access sending a bad token to its login page. It must not be followed into a 200."""
    text = run(monkeypatch, Fake(GOOD, status=status))
    assert text.count("mcp_portal_probe_success{") == 2 and "} 1.000" in text
    assert 'leg="mozart",source="live"} 0' in text and 'leg="dalza",source="live"} 0' in text


def test_wan_down_is_reported_beside_the_failure(monkeypatch):
    monkeypatch.setattr(probe, "wan_up", lambda: False)
    text = run(monkeypatch, Fake(GOOD, status=502))
    assert 'mcp_portal_probe_wan_up{service="mcp",source="live"} 0' in text


def test_without_a_credential_nothing_is_judged(monkeypatch):
    monkeypatch.delenv("MCP_PORTAL_CLIENT_SECRET")
    text = "\n".join(probe.check_portal({}).lines)
    assert 'mcp_portal_probe_configured{service="mcp",source="live"} 0' in text
    assert "mcp_portal_probe_success" not in text
    assert probe.check_rollup({}) is None


def test_the_secret_never_reaches_the_log(monkeypatch, capsys):
    run(monkeypatch, Fake(GOOD, status=401))
    assert "not-a-real-secret" not in "".join(capsys.readouterr())


def test_only_headings_inside_daily_results_count():
    assert probe.recorded_days(NOTE) == {"2026-12-20", "2026-12-21"}


def test_expected_days_split_at_sunday():
    got = probe.expected_days(date(2026, 12, 24))       # a Thursday
    assert list(got) == ["2026-12-13", "2026-12-20"]
    assert len(got["2026-12-13"]) == 7
    assert got["2026-12-20"][-1] == date(2026, 12, 23)
    assert list(probe.expected_days(date(2026, 12, 20))) == ["2026-12-13"], "Sunday owes only last week"


def _notes(present):
    def vault_read(code):
        for name, days in present.items():
            if name in code:
                return json.dumps({"content": "## Daily Results\n" + "".join(f"### {d}\n" for d in days)})
        return RuntimeError("File not found: x")
    return {"obsidian-personal-mcp_vault_read": vault_read}


@pytest.mark.parametrize("code_mode", [True, False])
def test_every_gap_is_found_and_a_missing_note_is_a_missing_week(code_mode):
    fake = Fake(_notes({"2026-12-20": ["2026-12-20", "2026-12-22"]}), code_mode)
    missing = probe.missing_days(probe.Portal(fake.url, ("id", "x")), date(2026, 12, 24))
    assert [d.day for d in missing] == [13, 14, 15, 16, 17, 18, 19, 21, 23]


def test_an_unreadable_vault_is_not_a_missed_rollup(monkeypatch):
    monkeypatch.setattr(probe, "URL", Fake({"obsidian-personal-mcp_vault_read": RuntimeError("502")}).url)
    assert probe.check_rollup({}) is None


def test_a_reply_the_portal_cut_short_is_not_judged(monkeypatch):
    """Real notes are longer than the portal returns. Judging a cut one would invent missing days."""
    cut = "## Daily Results\n### 2026-12-20\n\n--- TRUNCATED ---\nResponse was ~24,847 tokens."
    monkeypatch.setattr(probe, "URL", Fake({"obsidian-personal-mcp_vault_read": cut}).url)
    assert probe.check_rollup({}) is None


def test_only_headings_are_requested_from_the_portal():
    fake = Fake(_notes({"2026-12-20": ["2026-12-20"]}))
    probe.read_note(probe.Portal(fake.url, ("id", "x")), "2026-12-20")
    code = fake.requests[-1][0]["params"]["arguments"]["code"]
    assert 'split("\\n").filter(l => l.startsWith("#"))' in code


def test_a_missing_tool_is_not_a_missing_note(monkeypatch):
    monkeypatch.setattr(probe, "URL", Fake({"obsidian-personal-mcp_vault_read": RuntimeError("Tool not found")}).url)
    assert probe.check_rollup({}) is None


def test_metrics_file_is_written_whole(monkeypatch, tmp_path):
    monkeypatch.setattr(probe, "URL", Fake(GOOD).url)
    monkeypatch.setattr(probe, "OUT_DIR", str(tmp_path))
    assert probe.main(["portal", "--once"]) == 0
    assert [p.name for p in tmp_path.iterdir()] == ["mcp_portal_probe.prom"]
