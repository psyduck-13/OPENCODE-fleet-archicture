<#
.SYNOPSIS
    Cleanly uninstall OpenCode Fleet v2 launchers & scheduled tasks on Windows.

.EXAMPLE
    .\uninstall.ps1
    .\uninstall.ps1 -Purge
#>
[CmdletBinding()]
param(
    [switch]$Purge
)

$ErrorActionPreference = "Continue"

$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$LocalBin = Join-Path $HOME ".local\bin"
$StateDir = Join-Path $HOME ".config\fleet-v2"

Write-Host "[1/3] Stopping Fleet v2 processes & removing Scheduled Task..."
Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match 'orchestrator[\\/]tray_app\.py|orchestrator[\\/]orchestrator_widget\.py|node[\\/]node_widget\.py|node[\\/]node_agent\.py' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

Unregister-ScheduledTask -TaskName "OpenCodeFleetNodeAgent" -Confirm:$false -ErrorAction SilentlyContinue

Write-Host "[2/3] Removing launcher scripts..."
foreach ($f in @("fleet-ui.cmd", "node-setup.cmd", "fleet-node-agent.cmd")) {
    $p = Join-Path $LocalBin $f
    if (Test-Path $p) { Remove-Item -Force $p }
}

if ($Purge) {
    Write-Host "[3/3] Purging local state (~/.config/fleet-v2) and .venv-fleet..."
    if (Test-Path $StateDir) { Remove-Item -Recurse -Force $StateDir }
    $venv = Join-Path $RepoRoot ".venv-fleet"
    if (Test-Path $venv) { Remove-Item -Recurse -Force $venv }
} else {
    Write-Host "[3/3] Keeping ~/.config/fleet-v2 and .venv-fleet (pass -Purge to delete them)."
}

Write-Host ""
Write-Host "OpenCode Fleet v2 uninstalled. (Ollama and downloaded models were NOT removed.)"
