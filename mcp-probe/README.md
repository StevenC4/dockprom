# mcp-probe

Two checks that go through the MCP portal (`https://mcp.stevenc4.com/mcp`) the way a real client does.

| Container | Mode | Metrics | Alerts |
|---|---|---|---|
| `mcp-probe` | `portal` | `mcp_portal_probe_*` | `McpPortalProbeFailed`, `McpPortalProbeBlind` |
| `nutrition-rollup-check` | `rollup` | `nutrition_rollup_*` | `NutritionRollupMissed`, `NutritionRollupCheckBlind` |

The portal probe calls one read-only tool per tunnel every 5 minutes: UniFi `health_check` on mozart and
Obsidian `vault_list` on dalza. The rollup check reads this week's and last week's nutrition notes every
30 minutes and reports finished days that have no heading under `## Daily Results`.

## Credential

Both use a Cloudflare Access **service token**. To create one:

1. Zero Trust, Access controls, Service credentials, Service Tokens: create `mcp-probe`. Copy both values;
   the secret is shown once.
2. Add a policy with action **Service Auth** that includes this token to the Access application of the
   **portal**, and to those of the **UniFi Network** and **Obsidian Personal** MCP servers. The portal
   passes the token on, so a server without the policy refuses the call.
3. On mozart, from the root of this repo, run this and paste the values when asked:

   ```bash
   read -rp 'Client ID: ' id; read -rsp 'Client Secret: ' secret; echo
   (umask 077; printf 'MCP_PORTAL_CLIENT_ID=%s\nMCP_PORTAL_CLIENT_SECRET=%s\n' "$id" "$secret" > env/mcp-probe.env)
   unset id secret; make up
   ```

`docker logs --tail 5 mcp-probe` then shows `portal: mozart ok` and `portal: dalza ok`.

The token expires (one year by default). The probe then fails on both legs with `HTTP 302` or `HTTP 403`.

## Tests and drills

`make test-mcp-probe` runs the unit tests against a fake portal. `make drill-mcp-probe` publishes a failing
round under `source="drill"`, which fires the real alerts after about 10 minutes without touching the
portal or the vault. `make drill-mcp-probe-clear` removes it.
