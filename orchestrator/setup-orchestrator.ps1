<#
.SYNOPSIS
    One-command Windows setup for the OpenCode Fleet v2 Orchestrator.

.DESCRIPTION
    Sets up:
      1. .venv-fleet with PySide6
      2. config/fleet.json & config/masters.json (from *.example.json if missing)
      3. Shared ~/.config/fleet-v2/node.token (prompts if missing unless -NonInteractive)
      4. ~/.config/opencode/opencode.json with DeepSeek DGX, fleet-v2 MCP server
         (pointing to Windows Python), and the 4 modes:
         fleet-plan, fleet-execute, fleet-analyze, fleet-fast
      5. %USERPROFILE%\.local\bin\fleet-ui.cmd launcher (and adds to user PATH)
#>
[CmdletBinding()]
param(
    [switch]$NonInteractive
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $ScriptDir
$VenvDir = Join-Path $RepoRoot ".venv-fleet"
$StateDir = Join-Path $HOME ".config\fleet-v2"
$OcDir = Join-Path $HOME ".config\opencode"
$LocalBin = Join-Path $HOME ".local\bin"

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
    throw "Python 3 not found. Please install Python 3.10+ from https://python.org."
}

$PythonExe = Find-PythonExe

Write-Host "[0/5] Checking OpenCode CLI installation..."
$ocFound = $false
foreach ($c in @("opencode", "opencode.exe", "opencode.cmd")) {
    if (Get-Command $c -ErrorAction SilentlyContinue) { $ocFound = $true; break }
}
if (-not $ocFound) {
    foreach ($p in @(
        (Join-Path $HOME ".opencode\bin\opencode.exe"),
        (Join-Path $env:APPDATA "npm\opencode.cmd"),
        (Join-Path $env:LOCALAPPDATA "Programs\opencode\opencode.exe")
    )) {
        if (Test-Path $p) { $ocFound = $true; break }
    }
}
if ($ocFound) {
    Write-Host "  OpenCode already installed."
} else {
    Write-Host "  OpenCode CLI not detected on PATH. Install via: winget install Anomaly.OpenCode  OR  npm i -g opencode-ai" -ForegroundColor Yellow
}

Write-Host "[1/5] Preparing config files..."
$FleetJson = Join-Path $RepoRoot "config\fleet.json"
$MastersJson = Join-Path $RepoRoot "config\masters.json"
if (-not (Test-Path $FleetJson)) {
    Copy-Item (Join-Path $RepoRoot "config\fleet.example.json") $FleetJson
}
if (-not (Test-Path $MastersJson)) {
    Copy-Item (Join-Path $RepoRoot "config\masters.example.json") $MastersJson
}

New-Item -ItemType Directory -Force -Path $StateDir, $OcDir, $LocalBin | Out-Null

$TokenFile = Join-Path $StateDir "node.token"
if ((-not (Test-Path $TokenFile)) -and (-not $NonInteractive)) {
    $inputTok = Read-Host "Paste shared FLEET_NODE_TOKEN (leave blank to auto-generate)"
    if ($inputTok.Trim()) {
        & (Join-Path $RepoRoot "pair-key.ps1") -Node -Token $inputTok.Trim()
    } else {
        & (Join-Path $RepoRoot "pair-key.ps1") -Orchestrator
    }
}

Write-Host "[2/5] Installing PySide6 into .venv-fleet..."
$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
$VenvPyw = Join-Path $VenvDir "Scripts\pythonw.exe"
if (-not (Test-Path $VenvPy)) {
    if (Get-Command uv -ErrorAction SilentlyContinue) {
        & uv venv $VenvDir
    } else {
        & $PythonExe -m venv $VenvDir
    }
}
& $VenvPy -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('PySide6') else 1)"
$hasPySide = ($LASTEXITCODE -eq 0)

if (-not $hasPySide) {
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    if (Get-Command uv -ErrorAction SilentlyContinue) {
        & uv pip install --python $VenvPy PySide6
    } else {
        & $VenvPy -m pip install --upgrade pip PySide6
    }
    $pipExit = $LASTEXITCODE
    $ErrorActionPreference = $prevEap
    if ($pipExit -ne 0) { throw "Failed to install PySide6 (exit $pipExit)" }
} else {
    Write-Host "  PySide6 already installed in .venv-fleet."
}

Write-Host "[3/5] Generating ~/.config/opencode/opencode.json (4 modes + DeepSeek DGX + fleet-v2 MCP)..."
$OcJson = Join-Path $OcDir "opencode.json"
$GenScript = @'
import json, sys
from pathlib import Path

repo = Path(sys.argv[1])
out_path = Path(sys.argv[2])
python_exe = sys.argv[3]

masters = json.loads((repo / "config/masters.json").read_text(encoding="utf-8")).get("masters", {})
default_master = json.loads((repo / "config/masters.json").read_text(encoding="utf-8")).get("default_master", "deepseek")
active_m = masters.get(default_master) or masters["deepseek"]

prompts = {
    "plan": (repo / "opencode/prompts/plan.md").read_text(encoding="utf-8"),
    "execute": (repo / "opencode/prompts/execute.md").read_text(encoding="utf-8"),
    "analyze": (repo / "opencode/prompts/analyze.md").read_text(encoding="utf-8"),
    "fast": (repo / "opencode/prompts/fast.md").read_text(encoding="utf-8"),
}

cfg = {
    "$schema": "https://opencode.ai/config.json",
    "default_agent": "fleet-plan",
    "model": f"{active_m['provider']}/{active_m['model']}",
    "agents": {
        "fleet-plan": {
            "description": "Fleet v2 Planning Mode - analyses task, assigns nodes/models, builds checklist",
            "mode": "primary",
            "system": prompts["plan"],
            "steps": 25,
        },
        "fleet-execute": {
            "description": "Fleet v2 Execution Mode - dispatches plan tasks to Ollama nodes with verify-retry & escalation",
            "mode": "primary",
            "system": prompts["execute"],
            "steps": 40,
        },
        "fleet-analyze": {
            "description": "Fleet v2 Analysis Mode - verifies final work against every checklist item",
            "mode": "primary",
            "system": prompts["analyze"],
            "steps": 20,
        },
        "fleet-fast": {
            "description": "Fleet v2 Fast-Loop Mode - automatically runs auto-plan, auto-execute, and auto-verify for small defined tasks",
            "mode": "primary",
            "system": prompts["fast"],
            "steps": 60,
        },
    },
    "providers": {
        masters["deepseek"]["provider"]: {
            "name": "DeepSeek V4.1 Flash (DGX via LocalAI-Proxy)",
            "package": "@ai-sdk/openai-compatible",
            "settings": {
                "baseURL": masters["deepseek"]["base_url"],
                "apiKey": masters["deepseek"]["api_key"] or "local-zt",
            },
            "models": {
                masters["deepseek"]["model"]: {
                    "name": "DeepSeek V4.1 Flash (DGX 1M)",
                    "limit": {
                        "context": masters["deepseek"]["context_limit"],
                        "output": masters["deepseek"]["output_limit"],
                    },
                }
            },
        }
    },
    "mcp": {
        "servers": {
            "fleet-v2": {
                "type": "local",
                "command": [python_exe, str(repo / "mcp_server" / "server.py")],
            }
        }
    },
}

out_path.parent.mkdir(parents=True, exist_ok=True)
if out_path.is_file():
    bak = out_path.with_suffix(".json.bak")
    if not bak.is_file():
        bak.write_bytes(out_path.read_bytes())
out_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
print(f"  Wrote {out_path}")
'@
$GenScript | & $PythonExe - $RepoRoot $OcJson $PythonExe

Write-Host "[4/5] Creating launcher %USERPROFILE%\.local\bin\fleet-ui.cmd..."
$PyGui = if (Test-Path $VenvPyw) { $VenvPyw } else { $VenvPy }
$LauncherCmd = Join-Path $LocalBin "fleet-ui.cmd"
$LauncherBody = @"
@echo off
setlocal
set "REPO=$RepoRoot"
set "VENV_PY=$VenvPy"
set "VENV_PYW=$PyGui"
set "LOG=%USERPROFILE%\.cache\fleet-orchestrator-widget.log"
if not exist "%USERPROFILE%\.cache" mkdir "%USERPROFILE%\.cache"

if "%~1"=="--stop" (
    powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { `$_.CommandLine -match 'orchestrator[\\/]tray_app\.py|orchestrator[\\/]orchestrator_widget\.py' } | ForEach-Object { Stop-Process -Id `$_.ProcessId -Force -ErrorAction SilentlyContinue }"
    echo Fleet Orchestrator widget stopped.
    exit /b 0
)

if "%~1"=="--foreground" (
    shift
    "%VENV_PY%" "%REPO%\orchestrator\tray_app.py" --mode auto %1 %2 %3 %4 %5
    exit /b %ERRORLEVEL%
)

powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { `$_.CommandLine -match 'orchestrator[\\/]tray_app\.py|orchestrator[\\/]orchestrator_widget\.py|node[\\/]node_widget\.py' } | ForEach-Object { Stop-Process -Id `$_.ProcessId -Force -ErrorAction SilentlyContinue }"
start "" "%VENV_PYW%" "%REPO%\orchestrator\tray_app.py" --mode auto %*
echo fleet-ui launched in background. Floating Fleet-Control pill is active.
"@
Set-Content -Path $LauncherCmd -Value $LauncherBody -Encoding ASCII

# Ensure %USERPROFILE%\.local\bin is in User PATH
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (-not $userPath) { $userPath = "" }
$pathParts = $userPath -split ";" | Where-Object { $_ -ne "" }
if ($pathParts -notcontains $LocalBin) {
    $newPath = ($pathParts + $LocalBin) -join ";"
    [Environment]::SetEnvironmentVariable("Path", $newPath, "User")
    Write-Host "  Added $LocalBin to User PATH (open a new terminal to use 'fleet-ui' directly)."
}

Write-Host "[5/5] Windows Orchestrator setup complete!"
Write-Host "  * Next: if using Nemotron or OpenAI, run 'opencode auth login'."
Write-Host "  * Launch Orchestrator Widget: fleet-ui"
Write-Host "  * Launch OpenCode: opencode  (press Tab to switch between fleet-plan / fleet-execute / fleet-analyze / fleet-fast)"
