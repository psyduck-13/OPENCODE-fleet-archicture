<#
.SYNOPSIS
    Shared bearer token pairing script for OpenCode Fleet v2 on Windows.

.EXAMPLE
    .\pair-key.ps1
    .\pair-key.ps1 -Orchestrator
    .\pair-key.ps1 -Node
    .\pair-key.ps1 -Node -Token "your-shared-token"
    .\pair-key.ps1 -Hybrid
#>
[CmdletBinding()]
param(
    [switch]$Orchestrator,
    [switch]$Node,
    [switch]$Hybrid,
    [string]$Token = ""
)

$ErrorActionPreference = "Stop"

$StateDir = Join-Path $HOME ".config\fleet-v2"
$TokenFile = Join-Path $StateDir "node.token"

function Find-PythonExe {
    foreach ($cmd in @("python", "py")) {
        $found = Get-Command $cmd -ErrorAction SilentlyContinue
        if ($found -and $found.Source -notmatch "WindowsApps") { return $found.Source }
    }
    $localPy = Get-ChildItem -Path "$env:LOCALAPPDATA\Programs\Python\Python*\python.exe" -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
    if ($localPy) { return $localPy.FullName }
    return $null
}

function Save-FleetToken([string]$Tok) {
    $clean = ($Tok -replace '\s+', '')
    if (-not $clean) {
        throw "Error: token cannot be empty."
    }
    New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
    Set-Content -Path $TokenFile -Value $clean -Encoding ASCII
    # Restrict ACL to current user only (Windows equivalent of chmod 600)
    try {
        $me = "$env:USERDOMAIN\$env:USERNAME"
        & icacls $TokenFile /inheritance:r /grant:r "${me}:(R,W)" | Out-Null
    } catch { }
    Write-Host "Saved shared token to $TokenFile (restricted to current user)."
}

function New-FleetToken {
    $py = Find-PythonExe
    if ($py) {
        $tok = (& $py -c "import secrets; print(secrets.token_urlsafe(24))").Trim()
    } else {
        $bytes = New-Object byte[] 24
        [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
        $tok = [Convert]::ToBase64String($bytes).Replace('+', '-').Replace('/', '_').TrimEnd('=')
    }
    Save-FleetToken $tok
    Write-Host ""
    Write-Host "  Share this exact token with every Worker Node (or paste into ~/.config/fleet-v2/node.token):"
    Write-Host "  $tok"
    Write-Host ""
}

$Mode = ""
if ($Orchestrator) { $Mode = "orchestrator" }
elseif ($Node) { $Mode = "node" }
elseif ($Hybrid) { $Mode = "hybrid" }
else {
    Write-Host "=========================================="
    Write-Host "  OpenCode Fleet v2 - Key Pairing"
    Write-Host "=========================================="
    Write-Host "  1) Orchestrator   (generate or set shared node token)"
    Write-Host "  2) Node           (enter token generated on orchestrator)"
    Write-Host "  3) Hybrid         (generate OR enter shared token)"
    $choice = Read-Host "Choose device role [1/2/3]"
    switch ($choice) {
        "1" { $Mode = "orchestrator" }
        "2" { $Mode = "node" }
        "3" { $Mode = "hybrid" }
        default { throw "Invalid choice." }
    }
}

if ($Token) {
    Save-FleetToken $Token
    exit 0
}

switch ($Mode) {
    "orchestrator" {
        if (Test-Path $TokenFile) {
            $ans = Read-Host "A token already exists. Rotate/regenerate it? [y/N]"
            if ($ans -notmatch '^[Yy]$') {
                Write-Host "Keeping existing token in $TokenFile."
                exit 0
            }
        }
        $inputTok = Read-Host "Paste existing FLEET_NODE_TOKEN from your cluster (leave blank to auto-generate)"
        if ($inputTok.Trim()) {
            Save-FleetToken $inputTok
        } else {
            New-FleetToken
        }
        Write-Host "Next: if using Nemotron or OpenAI, run 'opencode auth login' once on this device."
    }
    "node" {
        $inputTok = Read-Host "Paste the shared FLEET_NODE_TOKEN from your Orchestrator"
        Save-FleetToken $inputTok
        Write-Host "Restart fleet-node-agent if it is already running to apply the new token."
    }
    "hybrid" {
        $inputTok = Read-Host "Paste existing FLEET_NODE_TOKEN (leave blank to auto-generate)"
        if ($inputTok.Trim()) {
            Save-FleetToken $inputTok
        } else {
            New-FleetToken
        }
        Write-Host "Next: if using Nemotron or OpenAI, run 'opencode auth login' once on this device."
    }
}
