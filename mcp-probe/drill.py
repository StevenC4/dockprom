"""Fire the real alerts from throwaway input: run both checks once against a fake portal whose dalza leg
is down and whose weekly notes stop two days ago. Everything is published under source="drill"."""

import json
import os
import sys
from datetime import datetime, timedelta

os.environ.update(PROBE_SOURCE="drill", MCP_PORTAL_CLIENT_ID="drill", MCP_PORTAL_CLIENT_SECRET="drill")

import probe  # noqa: E402  (reads PROBE_SOURCE at import)
from test_probe import GOOD, Fake  # noqa: E402

FILES = {"portal": "mcp_portal_probe_drill.prom", "rollup": "nutrition_rollup_drill.prom"}

if "--clear" in sys.argv:
    for name in FILES.values():
        path = os.path.join(probe.OUT_DIR, name)
        if os.path.exists(path):
            os.unlink(path)
    raise SystemExit("drill files removed")

today = datetime.now(probe.HOME_TZ).date()
skipped = {today - timedelta(days=1), today - timedelta(days=2)}


def vault_read(code):
    for name, days in probe.expected_days(today).items():
        if name in code:
            kept = "".join(f"### {d}\n" for d in days if d not in skipped)
            return json.dumps({"content": "## Daily Results\n" + kept})
    return RuntimeError("File not found")


probe.URL = Fake({**GOOD, "obsidian-personal-mcp_vault_list": RuntimeError("drill: HTTP 502"),
                  "obsidian-personal-mcp_vault_read": vault_read}).url
probe.check_portal({}).write(FILES["portal"])
probe.check_rollup({}).write(FILES["rollup"])
