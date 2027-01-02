[CmdletBinding()]
param(
    [switch]$All,
    [switch]$Codex,
    [switch]$Claude,
    [switch]$ClaudeDesktop,
    [switch]$OpenCode,
    [switch]$Gemini,
    [switch]$Antigravity,
    [switch]$VSCode,
    [switch]$Cursor,
    [switch]$Windsurf,
    [switch]$Zed,
    [switch]$Kiro,
    [switch]$Isolate,
    [switch]$Verify,
    [switch]$DryRun,
    [switch]$Force,
    [switch]$Hooks,
    [switch]$Portable,
    [string]$ToolProfile,
    [string]$Project,
    [string]$DbPath
)

$repo = Split-Path -Parent $PSScriptRoot
$entry = Join-Path $PSScriptRoot 'install_mcp_clients.py'

$clients = @()
if ($Codex) { $clients += 'codex' }
if ($Claude) { $clients += 'claude' }
if ($ClaudeDesktop) { $clients += 'claude-desktop' }
if ($OpenCode) { $clients += 'opencode' }
if ($Gemini) { $clients += 'gemini' }
if ($Antigravity) { $clients += 'antigravity' }
if ($VSCode) { $clients += 'vscode' }
if ($Cursor) { $clients += 'cursor' }
if ($Windsurf) { $clients += 'windsurf' }
if ($Zed) { $clients += 'zed' }
if ($Kiro) { $clients += 'kiro' }

$argsList = @($entry)
if ($All) { $argsList += '--all' }
if ($clients.Count -gt 0) { $argsList += $clients }
if ($Isolate) { $argsList += '--isolate' }
if ($Verify) { $argsList += '--verify' }
if ($DryRun) { $argsList += '--dry-run' }
if ($Force) { $argsList += '--force' }
if ($Hooks) { $argsList += '--hooks' }
if ($Portable) { $argsList += '--portable' }
if ($ToolProfile) { $argsList += @('--tool-profile', $ToolProfile) }
if ($DbPath) { $argsList += @('--db-path', $DbPath) }
if ($Project) { $argsList += @('--project', $Project) }

$uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
if ($uv) {
    & $uv run --project $repo python @argsList
    exit $LASTEXITCODE
}

$python = (Get-Command python -ErrorAction SilentlyContinue).Source
if ($python) {
    & $python @argsList
    exit $LASTEXITCODE
}

throw "Neither uv nor python was found on PATH. Install uv: https://docs.astral.sh/uv/"
