<#
.SYNOPSIS
    Self-healing unified Windows installer for OpenCode Fleet v2.

.DESCRIPTION
    Windows PowerShell equivalent of install.sh.
    Detects existing installations, checks codebase SHA-256 fingerprint against
    ~/.config/fleet-v2/install.sha256, and installs/updates Worker Node,
    Orchestrator, or Both.

.EXAMPLE
    .\install.ps1
    .\install.ps1 -Orchestrator
    .\install.ps1 -Node -NodeId raja-win -NodeName RAJA -NodeIp 10.206.180.228
    .\install.ps1 -Both -NodeId raja-win -NodeName RAJA -NodeIp 10.206.180.228
#>
[CmdletBinding()]
param(
    [switch]$Node,
    [switch]$Orchestrator,
    [switch]$Both,
    [string]$NodeId = "",
    [string]$NodeName = "",
    [string]$NodeIp = "",
    [switch]$PullModels,
    [switch]$NonInteractive
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$StateDir = Join-Path $HOME ".config\fleet-v2"
$StampFile = Join-Path $StateDir "install.sha256"
$LocalBin = Join-Path $HOME ".local\bin"
$VenvDir = Join-Path $RepoRoot ".venv-fleet"

function Find-PythonExe {
    $candidates = @()
    foreach ($cmd in @("python", "py")) {
        $found = Get-Command $cmd -ErrorAction SilentlyContinue
        if ($found -and $found.Source -notmatch "WindowsApps") {
            $candidates += $found.Source
        }
    }
    $localPy = Get-ChildItem -Path "$env:LOCALAPPDATA\Programs\Python\Python*\python.exe" -ErrorAction SilentlyContinue | Sort-Object FullName -Descending
    foreach ($p in $localPy) { $candidates += $p.FullName }
    foreach ($c in $candidates) {
        if (Test-Path $c) { return $c }
    }
    throw "Python 3 not found. Please install Python 3.10+ from https://python.org and re-run."
}

$PythonExe = Find-PythonExe

function Get-CodebaseFingerprint {
    $pyCode = @'
import hashlib, pathlib, sys
root = pathlib.Path(sys.argv[1])
h = hashlib.sha256()
skip_dirs = {".venv-fleet", "__pycache__", ".git", ".fleet"}
for p in sorted(root.rglob("*")):
    rel = p.relative_to(root)
    if any(part in skip_dirs for part in rel.parts):
        continue
    if p.is_file() and p.suffix in (".py", ".sh", ".ps1", ".md", ".json"):
        if p.name in ("fleet.json", "masters.json", "opencode.json"):
            continue
        h.update(rel.as_posix().encode("utf-8"))
        h.update(p.read_bytes())
print(h.hexdigest())
'@
    $out = $pyCode | & $PythonExe - $RepoRoot
    return ($out -join "`n").Trim()
}

function Test-ExistingInstall {
    if (Test-Path (Join-Path $LocalBin "fleet-ui.cmd")) { return $true }
    if (Test-Path (Join-Path $LocalBin "node-setup.cmd")) { return $true }
    if (Test-Path $StampFile) { return $true }
    return $false
}

function Repair-IfBroken {
    $venvPy = Join-Path $VenvDir "Scripts\python.exe"
    if (Test-Path $VenvDir) {
        $ok = $false
        if (Test-Path $venvPy) {
            try {
                & $venvPy -c "import sys" 2>$null
                if ($LASTEXITCODE -eq 0) { $ok = $true }
            } catch { $ok = $false }
        }
        if (-not $ok) {
            Write-Host "[repair] Detected corrupted .venv-fleet - recreating cleanly..."
            Remove-Item -Recurse -Force $VenvDir
        } else {
            & $venvPy -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('PySide6') else 1)"
            if ($LASTEXITCODE -ne 0) {
                Write-Host "[repair] .venv-fleet is missing PySide6 - setup will install it cleanly."
            }
        }
    }
}

$CurrentFp = Get-CodebaseFingerprint
$Action = "install"

if ((Test-ExistingInstall) -and (-not $NonInteractive)) {
    $InstalledFp = ""
    if (Test-Path $StampFile) {
        $InstalledFp = (Get-Content -Raw $StampFile).Trim()
    }
    Write-Host "=========================================="
    Write-Host "  Existing OpenCode Fleet v2 Detected"
    Write-Host "=========================================="
    if ($InstalledFp -and ($InstalledFp -eq $CurrentFp)) {
        Write-Host "  Status: UP TO DATE (matches this codebase)"
    } elseif ($InstalledFp) {
        Write-Host "  Status: OUTDATED (differs from this codebase)"
    } else {
        Write-Host "  Status: UNKNOWN VERSION (no fingerprint recorded yet)"
    }
    Write-Host ""
    Write-Host "  1) Update          (keep token & models, sync scripts/launchers)"
    Write-Host "  2) Reinstall       (repair venv & rerun full setup)"
    Write-Host "  3) Quit untouched  (make no changes)"
    $actChoice = Read-Host "Choose action [1/2/3]"
    switch ($actChoice) {
        "1" { $Action = "update" }
        "2" { $Action = "reinstall" }
        "3" { Write-Host "Exited without making any changes."; exit 0 }
        default { throw "Invalid choice - exiting untouched." }
    }
}

$Mode = ""
if ($Both) { $Mode = "both" }
elseif ($Orchestrator) { $Mode = "orchestrator" }
elseif ($Node) { $Mode = "node" }
else {
    Write-Host "=========================================="
    Write-Host "  OpenCode Fleet v2 - Windows Setup"
    Write-Host "=========================================="
    Write-Host "  1) Worker Node      (Ollama + Node Agent + Node Widget)"
    Write-Host "  2) Orchestrator     (OpenCode 3-Mode MCP + Orchestrator Widget)"
    Write-Host "  3) Both             (Controller + Local Worker)"
    $choice = Read-Host "Choose setup type [1/2/3]"
    switch ($choice) {
        "1" { $Mode = "node" }
        "2" { $Mode = "orchestrator" }
        "3" { $Mode = "both" }
        default { throw "Invalid choice." }
    }
}

if ($Action -eq "reinstall") {
    Write-Host "[reinstall] Cleaning previous launchers & tasks..."
    & (Join-Path $RepoRoot "uninstall.ps1")
}

Repair-IfBroken

$TokenFile = Join-Path $StateDir "node.token"

switch ($Mode) {
    "node" {
        if (-not (Test-Path $TokenFile) -and (-not $NonInteractive)) {
            & (Join-Path $RepoRoot "pair-key.ps1") -Node
        }
        $nodeArgs = @{}
        if ($NodeId) { $nodeArgs["NodeId"] = $NodeId }
        if ($NodeName) { $nodeArgs["NodeName"] = $NodeName }
        if ($NodeIp) { $nodeArgs["NodeIp"] = $NodeIp }
        if ($PullModels) { $nodeArgs["PullModels"] = $true }
        if ($NonInteractive) { $nodeArgs["NonInteractive"] = $true }
        & (Join-Path $RepoRoot "node\setup-node.ps1") @nodeArgs
    }
    "orchestrator" {
        if (-not (Test-Path $TokenFile) -and (-not $NonInteractive)) {
            & (Join-Path $RepoRoot "pair-key.ps1") -Orchestrator
        }
        $orchArgs = @{}
        if ($NonInteractive) { $orchArgs["NonInteractive"] = $true }
        & (Join-Path $RepoRoot "orchestrator\setup-orchestrator.ps1") @orchArgs
    }
    "both" {
        if (-not (Test-Path $TokenFile) -and (-not $NonInteractive)) {
            & (Join-Path $RepoRoot "pair-key.ps1") -Hybrid
        }
        $orchArgs = @{}
        if ($NonInteractive) { $orchArgs["NonInteractive"] = $true }
        & (Join-Path $RepoRoot "orchestrator\setup-orchestrator.ps1") @orchArgs
        Write-Host ""
        Write-Host "--- Now setting up local Worker Node ---"
        $nodeArgs = @{}
        if ($NodeId) { $nodeArgs["NodeId"] = $NodeId }
        if ($NodeName) { $nodeArgs["NodeName"] = $NodeName }
        if ($NodeIp) { $nodeArgs["NodeIp"] = $NodeIp }
        if ($PullModels) { $nodeArgs["PullModels"] = $true }
        if ($NonInteractive) { $nodeArgs["NonInteractive"] = $true }
        & (Join-Path $RepoRoot "node\setup-node.ps1") @nodeArgs
    }
}

New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
Set-Content -Path (Join-Path $StateDir "install_mode.txt") -Value $Mode -Encoding UTF8
Set-Content -Path $StampFile -Value $CurrentFp -Encoding UTF8
Write-Host "[ok] Installation fingerprint recorded ($($CurrentFp.Substring(0, 12))) [mode=$Mode]."
