# Uninstall

This guide removes AllBrain MCP from your system completely — the repository, virtual environment, shared database, and all client MCP registrations.

## Remove MCP client registrations

Before deleting files, remove the `allbrain` entry from every MCP client that loaded it.

### Codex

Open `~/.codex/config.toml` (or `%USERPROFILE%\.codex\config.toml` on Windows) and remove the `[mcp_servers.allbrain]` section.

If you used the project-local `.codex/config.toml`, the entry disappears when you delete the repository.

### Claude Code

Open `.mcp.json` (project-local or global at `~/.mcp.json`) and delete the `allbrain` entry from `mcpServers`.

### OpenCode

Open `opencode.json` (project-local `opencode.json` or global at `~/.config/opencode/opencode.json`) and remove the `allbrain` block from `mcp.servers` (older files: directly from `mcp`).

### Antigravity

Open the MCP config file:

- **Windows**: `%USERPROFILE%\.gemini\config\mcp_config.json`
- **macOS/Linux**: `~/.gemini/config/mcp_config.json`

Also check legacy `%USERPROFILE%\.gemini\antigravity\mcp_config.json` (`~/.gemini/antigravity/mcp_config.json`) if present; `allbrain uninstall` cleans up both paths automatically.

Remove the `allbrain` entry from `mcpServers`.

### VS Code, Cursor, Windsurf, Zed, Kiro

Open the editor's MCP configuration file and remove the `allbrain` entry from `mcpServers`.

Typical locations:

| Client | Config file |
|---|---|
| VS Code / Cursor | `.vscode/mcp.json` or global `mcp.json` |
| Windsurf | `.codeium/windsurf/mcp_config.json` |
| Zed | `~/.config/zed/mcp.json` |
| Kiro | `.kiro/settings/mcp.json` or global equivalent |

### Gemini CLI

Open the Gemini CLI configuration and remove the `allbrain` entry. The location depends on the CLI version; check `~/.gemini/` for relevant config files.

### Kiro CLI

Remove the `allbrain` entry from `.kiro/settings/mcp.json` or the global equivalent.

## Remove lifecycle hooks

`allbrain uninstall` removes the lifecycle hooks that `allbrain install --hooks` wrote, in addition to the MCP entries:

- **Claude Code**: removes only the AllBrain hook commands (recognised by the same `allbrain hook ...` rule the installer uses, including old entries without `--claude`) from `<project>/.claude/settings.json`. Foreign hooks, other settings, their order and shared matcher groups stay; empty matcher groups and event lists that only held AllBrain entries disappear. The file is backed up to `settings.json.bak` before it is changed, like install does. If there is nothing of ours in it, the file is not touched.
- **Cursor and Codex**: removes `.allbrain/hooks/cursor-hooks.json` or `.allbrain/hooks/codex-hooks.json` only when it is an AllBrain template (recognised by its AllBrain note and commands), after the same `.bak` backup. A foreign file with that name stays.
- Uninstalling one client touches only that client's hooks. The database, memories and every other file under `.allbrain` stay untouched; `--delete-data` still controls the database.
- `--dry-run` prints what would be removed without writing or creating backup files.

The command prints which hooks were removed, the event names and the file path. Manual alternative: delete the `allbrain hook ...` commands from `.claude/settings.json` and the AllBrain template files under `.allbrain/hooks/`.

## Delete the repository

```bash
rm -rf allbrain-mcp
```

On Windows:

```powershell
Remove-Item -Recurse -Force allbrain-mcp
```

## Remove the database (optional)

The shared database is kept after deleting the repository so that data survives reinstallation. Back it up first if you want to keep the data. The backup holds every project; `allbrain export` writes only the current one:

```shell
allbrain backup --output allbrain-backup.db --db-path ~/.allbrain/allbrain.db
```

### Using `allbrain uninstall --delete-data`

```shell
allbrain uninstall --delete-data
```

With `--delete-data`, `allbrain uninstall` prints the resolved database path and asks `Delete this database?` before any client configuration is modified. `--yes` skips the prompt. Declining exits with code 0 and changes nothing; a closed stdin at the prompt exits with code 1 and also changes nothing. `--dry-run` reports only and does not prompt. The database's `-wal` and `-shm` sidecar files and its `.startup.log` are deleted as well. If deletion fails with an `OSError`, close running AllBrain processes (`allbrain processes --kill`) and retry.

**Script authors:** without `--yes`, a non-interactive `allbrain uninstall --delete-data` invocation will abort with exit code 1 and change nothing.

To remove it manually instead:

```bash
rm -rf ~/.allbrain
```

On Windows:

```powershell
Remove-Item -Recurse -Force "$env:USERPROFILE\.allbrain"
```

This deletes all stored events, sessions, and configuration data.

## Remove Python dependencies (optional)

If you no longer need the project's virtual environment, delete it:

```bash
rm -rf .venv
```

The virtual environment is inside the repository and is removed with the repository in the step above.

## Remove the uv cache (optional)

```bash
uv cache clean
```

## Verify removal

Confirm that no `allbrain` entries remain:

```bash
grep -r "allbrain" ~/.mcp.json ~/.codex/config.toml ~/.config/opencode/opencode.json 2>/dev/null || echo "No references found"
```

On Windows:

```powershell
Select-String -Path "$env:USERPROFILE\.mcp.json", "$env:USERPROFILE\.codex\config.toml", "$env:USERPROFILE\.config\opencode\opencode.json" -Pattern "allbrain" 2>$null
```

If any references remain, remove them manually using the client-specific steps above.
