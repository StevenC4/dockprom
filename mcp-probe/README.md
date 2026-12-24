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
2. Create one Access policy with action **Service Auth** that includes this token. Not Allow: that needs a
   user login, and the portal answers `HTTP 401`. Attach it to three Access applications: the portal
   (`mcp.stevenc4.com`), `unifi-network-mcp` and `obsidian-personal-mcp`. The applications named after
   those servers' own hostnames do not need it.
3. In the portal's settings, "Require user auth" must be off for those two servers. Cloudflare hides a
   server from service tokens while it is on.
4. On mozart, from the root of this repo, run this and paste the values when asked:

   ```bash
   bash -c 'read -rp "Client ID: " id; read -rsp "Client Secret: " secret; echo; umask 077; printf "MCP_PORTAL_CLIENT_ID=%s\nMCP_PORTAL_CLIENT_SECRET=%s\n" "$id" "$secret" > env/mcp-probe.env'
   ```

   ```bash
   docker compose -f docker-compose.base.yaml -f docker-compose.mozart.yaml up -d --no-deps mcp-probe nutrition-rollup-check
   ```

`docker logs --tail 5 mcp-probe` then shows `portal: mozart ok` and `portal: dalza ok`.

`HTTP 401` on both legs means the portal did not accept the token: a wrong value, an expired token (one
year by default), or a policy that is missing or not Service Auth. The reply is the same for all of them.

## Tests and drills

`make test-mcp-probe` runs the unit tests against a fake portal. `make drill-mcp-probe` publishes a failing
round under `source="drill"`, which fires the real alerts after about 10 minutes without touching the
portal or the vault. `make drill-mcp-probe-clear` removes it.
