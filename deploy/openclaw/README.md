# Stock GPLM for OpenClaw

OpenClaw is installed and configured by the owner. This package installs only the
narrow Stock GPLM skill; it does not read or edit `openclaw.json`.

From the repository root, run:

```powershell
.\deploy\openclaw\install.ps1
```

The installer idempotently copies the skill to
`%USERPROFILE%\.openclaw\skills\stock-gplm` and checks that
`gplm agent get_health` works. Then:

1. Restart the OpenClaw gateway.
2. Confirm the Telegram DM allowlist contains only the owner.
3. Keep the model provider on local Ollama so chat usage costs nothing.
4. Send `status` to the bot on Telegram.

## Security

The skill may run only `gplm agent` and its fixed S30 MCP tool list. It has no general
shell workflow. Writes merely create a two-minute confirmation request. The agent must
never approve it; the owner confirms in the app, runs `gplm approve <id>` on the PC, or
uses the phone button. The local API token remains revocable. Do not expose a public API
port or broaden the Telegram allowlist.
