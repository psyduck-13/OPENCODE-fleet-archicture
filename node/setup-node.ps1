<#
.SYNOPSIS
    One-command Windows setup for an Ollama Worker Node PC on ZeroTier.

.EXAMPLE
    .\node\setup-node.ps1 -NodeId raja-win -NodeName RAJA -NodeIp 10.206.180.228
    .\node\setup-node.ps1 -NodeId raja-win -NodeName RAJA -NodeIp 10.206.180.228 -PullModels
#>
[CmdletBinding()]
param(
    [string]$NodeId = "",
    [string]$NodeName = "",
    [string]$NodeIp = "",
    [int]$AgentPort = 9100,
    [int]$OllamaPort = 11434,
    [string]$ZeroTierSubnet = "10.206.180.0/24",
    [switch]$PullModels,
    [switch]$NonInteractive
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $ScriptDir
$StateDir = Join-Path $HOME ".config\fleet-v2"
$LocalBin = Join-Path $HOME ".local\bin"
$VenvDir = Join-Path $RepoRoot ".venv-fleet"
$DefaultModels = @("qwen2.5-coder:14b", "qwen3:14b", "gpt-oss:20b", "gemma4:12b", "devstral-small-2:24b")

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
    throw "Python 3 not found."
}

$PythonExe = Find-PythonExe
$PythonwExe = Join-Path (Split-Path $PythonExe) "pythonw.exe"
if (-not (Test-Path $PythonwExe)) { $PythonwExe = $PythonExe }

if (-not $NodeId) { $NodeId = if ($NonInteractive) { $env:COMPUTERNAME.ToLower() } else { Read-Host "Node ID (e.g. raja-win)" } }
if (-not $NodeName) { $NodeName = if ($NonInteractive) { $env:COMPUTERNAME } else { Read-Host "Display Name (e.g. $env:COMPUTERNAME)" } }
if (-not $NodeIp) { $NodeIp = if ($NonInteractive) { "127.0.0.1" } else { Read-Host "ZeroTier IP to bind (e.g. 10.206.180.228)" } }

Write-Host "[1/6] Checking Ollama..."
$ollamaBin = (Get-Command ollama -ErrorAction SilentlyContinue).Source
if (-not $ollamaBin) {
    $cand = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
    if (Test-Path $cand) { $ollamaBin = $cand }
}
if ($ollamaBin) {
    Write-Host "  Found Ollama at $ollamaBin"
} else {
    Write-Host "  Ollama not installed. Download from https://ollama.com/download/windows or run: winget install Ollama.Ollama" -ForegroundColor Yellow
}

Write-Host "[2/6] Configuring Ollama user environment variables..."
[Environment]::SetEnvironmentVariable("OLLAMA_HOST", "0.0.0.0:$OllamaPort", "User")
[Environment]::SetEnvironmentVariable("OLLAMA_CONTEXT_LENGTH", "16384", "User")
[Environment]::SetEnvironmentVariable("OLLAMA_NUM_PARALLEL", "1", "User")
[Environment]::SetEnvironmentVariable("OLLAMA_MAX_LOADED_MODELS", "1", "User")
[Environment]::SetEnvironmentVariable("OLLAMA_KEEP_ALIVE", "15m", "User")
$env:OLLAMA_HOST = "0.0.0.0:$OllamaPort"
Write-Host "  Set OLLAMA_HOST=0.0.0.0:$OllamaPort (restart Ollama tray app for this to take effect)."

Write-Host "[3/6] Configuring Windows Firewall rules for ZeroTier subnet ($ZeroTierSubnet)..."
$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if ($isAdmin) {
    New-NetFirewallRule -DisplayName "Fleet v2 Node Agent ($AgentPort)" -Direction Inbound -Protocol TCP -LocalPort $AgentPort -RemoteAddress $ZeroTierSubnet -Action Allow -ErrorAction SilentlyContinue | Out-Null
    New-NetFirewallRule -DisplayName "Fleet v2 Ollama API ($OllamaPort)" -Direction Inbound -Protocol TCP -LocalPort $OllamaPort -RemoteAddress $ZeroTierSubnet -Action Allow -ErrorAction SilentlyContinue | Out-Null
    Write-Host "  Firewall rules ensured for ports $AgentPort & $OllamaPort."
} else {
    Write-Host "  Not running as Administrator - skipping firewall rules. If peers cannot connect, run in an elevated PowerShell:" -ForegroundColor Yellow
    Write-Host "    New-NetFirewallRule -DisplayName 'Fleet v2 Node Agent' -Direction Inbound -Protocol TCP -LocalPort $AgentPort -RemoteAddress $ZeroTierSubnet -Action Allow"
    Write-Host "    New-NetFirewallRule -DisplayName 'Fleet v2 Ollama API' -Direction Inbound -Protocol TCP -LocalPort $OllamaPort -RemoteAddress $ZeroTierSubnet -Action Allow"
}

Write-Host "[4/6] Checking shared bearer token..."
New-Item -ItemType Directory -Force -Path $StateDir, $LocalBin | Out-Null
$TokenFile = Join-Path $StateDir "node.token"
if ((-not (Test-Path $TokenFile)) -and (-not $NonInteractive)) {
    & (Join-Path $RepoRoot "pair-key.ps1") -Node
}

Write-Host "[5/6] Setting up .venv-fleet (PySide6) and Windows launchers..."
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
if ($LASTEXITCODE -ne 0) {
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
}

# Create node-agent background launcher script
$AgentCmd = Join-Path $LocalBin "fleet-node-agent.cmd"
$AgentCmdBody = @"
@echo off
setlocal
set "REPO=$RepoRoot"
if "%~1"=="--stop" (
    powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { `$_.CommandLine -match 'node[\\/]node_agent\.py' } | ForEach-Object { Stop-Process -Id `$_.ProcessId -Force -ErrorAction SilentlyContinue }"
    echo Fleet Node Agent stopped.
    exit /b 0
)
if "%~1"=="--foreground" (
    "$PythonExe" "%REPO%\node\node_agent.py" --node-id "$NodeId" --node-name "$NodeName" --bind "$NodeIp" --port $AgentPort
    exit /b %ERRORLEVEL%
)
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { `$_.CommandLine -match 'node[\\/]node_agent\.py' } | ForEach-Object { Stop-Process -Id `$_.ProcessId -Force -ErrorAction SilentlyContinue }"
start "" "$PythonwExe" "%REPO%\node\node_agent.py" --node-id "$NodeId" --node-name "$NodeName" --bind "$NodeIp" --port $AgentPort
echo Fleet Node Agent started for $NodeName ($NodeIp`:$AgentPort).
"@
Set-Content -Path $AgentCmd -Value $AgentCmdBody -Encoding ASCII

# Register logon Scheduled Task for node_agent (no admin required for current user)
try {
    $taskAction = New-ScheduledTaskAction -Execute $PythonwExe -Argument "`"$RepoRoot\node\node_agent.py`" --node-id $NodeId --node-name `"$NodeName`" --bind $NodeIp --port $AgentPort" -WorkingDirectory $RepoRoot
    $taskTrigger = New-ScheduledTaskTrigger -AtLogOn
    $taskSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName "OpenCodeFleetNodeAgent" -Action $taskAction -Trigger $taskTrigger -Settings $taskSettings -Force | Out-Null
    Write-Host "  Registered logon task 'OpenCodeFleetNodeAgent'."
} catch {
    Write-Host "  Could not register Scheduled Task (use 'fleet-node-agent' manually): $_" -ForegroundColor Yellow
}

$PyGui = if (Test-Path $VenvPyw) { $VenvPyw } else { $VenvPy }
$NodeUiCmd = Join-Path $LocalBin "node-setup.cmd"
$NodeUiBody = @"
@echo off
setlocal
set "REPO=$RepoRoot"
if "%~1"=="--stop" (
    powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { `$_.CommandLine -match 'orchestrator[\\/]tray_app\.py|node[\\/]node_widget\.py' } | ForEach-Object { Stop-Process -Id `$_.ProcessId -Force -ErrorAction SilentlyContinue }"
    echo Fleet Node widget stopped.
    exit /b 0
)
if "%~1"=="--foreground" (
    shift
    "$VenvPy" "%REPO%\orchestrator\tray_app.py" --mode auto --agent-url "http://127.0.0.1:$AgentPort" %1 %2 %3 %4 %5
    exit /b %ERRORLEVEL%
)
start "" "$PyGui" "%REPO%\orchestrator\tray_app.py" --mode auto --agent-url "http://127.0.0.1:$AgentPort" %*
echo node-setup launched in background.
"@
Set-Content -Path $NodeUiCmd -Value $NodeUiBody -Encoding ASCII

# Ensure %USERPROFILE%\.local\bin is in User PATH
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (-not $userPath) { $userPath = "" }
$pathParts = $userPath -split ";" | Where-Object { $_ -ne "" }
if ($pathParts -notcontains $LocalBin) {
    [Environment]::SetEnvironmentVariable("Path", (($pathParts + $LocalBin) -join ";"), "User")
}

if ($PullModels -and $ollamaBin) {
    Write-Host "[6/6] Pulling default Ollama models..."
    foreach ($m in $DefaultModels) {
        Write-Host "  -> ollama pull $m"
        & $ollamaBin pull $m
    }
} else {
    Write-Host "[6/6] Skipping model pulls (pass -PullModels to download the 5 default models)."
}

Write-Host ""
Write-Host "Windows Node setup complete for $NodeName ($NodeIp`:$AgentPort)."
Write-Host "  * Start node agent now: fleet-node-agent"
Write-Host "  * Launch widget:        node-setup"
