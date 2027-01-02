<#
.SYNOPSIS
    OpenCode Fleet v2 — Automated Windows Worker Node Setup
.DESCRIPTION
    Configures Ollama (ZeroTier binding + firewall), pairs the shared FLEET_NODE_TOKEN,
    installs PySide6 into .venv-fleet, and creates launcher scripts for:
      - node-agent.bat  (background worker agent on ZeroTier IP:9100)
      - node-setup.bat  (PySide6 Worker Node Widget)
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\node\setup-node.ps1 -NodeId win-laptop -Name Windows-Worker -Ip 10.206.180.99
#>
param(
    [string]$NodeId = "",
    [string]$Name = "",
    [string]$Ip = "",
    [int]$AgentPort = 9100,
    [int]$OllamaPort = 11434,
    [string]$AllowedSubnet = "10.206.180.0/24",
    [string]$Token = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$StateDir = Join-Path $env:USERPROFILE ".config\fleet-v2"
$TokenPath = Join-Path $StateDir "node.token"
$VenvDir = Join-Path $RepoRoot ".venv-fleet"

Write-Host "==========================================" -ForegroundColor Cyan
Write-Host "  OpenCode Fleet v2 - Windows Worker Node " -ForegroundColor Cyan
Write-Host "==========================================" -ForegroundColor Cyan

if (-not $NodeId) { $NodeId = Read-Host "Node ID (e.g. win-rtx)" }
if (-not $Name)   { $Name   = Read-Host "Display Name (e.g. Raj-Windows)" }
if (-not $Ip)     { $Ip     = Read-Host "ZeroTier IP to bind (e.g. 10.206.180.99)" }

Write-Host "[1/5] Checking Python & Ollama..." -ForegroundColor Yellow
$PyCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $PyCmd) { throw "Python 3.10+ not found on PATH. Install Python from https://python.org" }

$OllamaCmd = Get-Command ollama -ErrorAction SilentlyContinue
if (-not $OllamaCmd) {
    $Cand = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
    if (-not (Test-Path $Cand)) {
        Write-Warning "Ollama not found yet. Install from https://ollama.com/download/windows"
    }
}

Write-Host "[2/5] Setting user environment variables for Ollama..." -ForegroundColor Yellow
[Environment]::SetEnvironmentVariable("OLLAMA_HOST", "${Ip}:${OllamaPort}", "User")
[Environment]::SetEnvironmentVariable("OLLAMA_KEEP_ALIVE", "15m", "User")
$env:OLLAMA_HOST = "${Ip}:${OllamaPort}"

Write-Host "[3/5] Opening Windows Firewall rules (Private profile, $AllowedSubnet, ports $AgentPort & $OllamaPort)..." -ForegroundColor Yellow
try {
    $fwArgs = @{ Direction = "Inbound"; Action = "Allow"; Protocol = "TCP"; Profile = "Private"; ErrorAction = "SilentlyContinue" }
    if ($AllowedSubnet) { $fwArgs["RemoteAddress"] = $AllowedSubnet }
    New-NetFirewallRule -DisplayName "Fleet v2 Node Agent ($AgentPort)" -LocalPort $AgentPort @fwArgs | Out-Null
    New-NetFirewallRule -DisplayName "Fleet v2 Ollama ($OllamaPort)" -LocalPort $OllamaPort @fwArgs | Out-Null
} catch {
    Write-Warning "Could not add firewall rules automatically (re-run PowerShell as Administrator if remote probes fail)."
}

Write-Host "[4/5] Configuring shared FLEET_NODE_TOKEN..." -ForegroundColor Yellow
New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
if (-not $Token) {
    if (Test-Path $TokenPath) {
        Write-Host "  Keeping existing token at $TokenPath"
    } else {
        $Token = Read-Host "Paste the shared FLEET_NODE_TOKEN from your Orchestrator"
        if (-not $Token) { throw "Token cannot be empty." }
    }
}
if ($Token) {
    Set-Content -Path $TokenPath -Value $Token.Trim() -NoNewline -Encoding ASCII
    icacls $TokenPath /inheritance:r /grant:r "${env:USERNAME}:(R,W)" | Out-Null
    Write-Host "  Saved token to $TokenPath (restricted ACL)"
}

Write-Host "[5/5] Setting up Python venv (PySide6) & launchers..." -ForegroundColor Yellow
if (-not (Test-Path $VenvDir)) {
    & python -m venv $VenvDir
}
$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
$VenvPyw = Join-Path $VenvDir "Scripts\pythonw.exe"
& $VenvPy -m pip install --upgrade pip pyside6 | Out-Null

$AgentBat = Join-Path $RepoRoot "start-node-agent.bat"
@"
@echo off
set OLLAMA_HOST=${Ip}:${OllamaPort}
start "" /min "$VenvPy" "$RepoRoot\node\node_agent.py" --node-id "$NodeId" --node-name "$Name" --bind "$Ip" --port $AgentPort --ollama-url "http://${Ip}:${OllamaPort}"
"@ | Set-Content -Path $AgentBat -Encoding ASCII

$WidgetBat = Join-Path $RepoRoot "node-setup.bat"
@"
@echo off
start "" "$VenvPyw" "$RepoRoot\node\node_widget.py" --agent-url "http://127.0.0.1:$AgentPort"
"@ | Set-Content -Path $WidgetBat -Encoding ASCII

Write-Host ""
Write-Host "Windows Worker Node setup complete for $Name (${Ip}:$AgentPort)!" -ForegroundColor Green
Write-Host "  1. Start Agent : .\start-node-agent.bat"
Write-Host "  2. Launch UI   : .\node-setup.bat"
Write-Host "  3. Restart Ollama app once so it picks up OLLAMA_HOST=${Ip}:${OllamaPort}."
