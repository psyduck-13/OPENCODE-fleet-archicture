<#
.SYNOPSIS
    Manage & sync desired Ollama models on any Windows Fleet v2 node.

.EXAMPLE
    .\sync-ollama-models.ps1
    .\sync-ollama-models.ps1 -DryRun
    .\sync-ollama-models.ps1 -Prune
    .\sync-ollama-models.ps1 -Add "qwen2.5-coder:14b"
    .\sync-ollama-models.ps1 -Remove "llama3:8b"
#>
[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$Prune,
    [switch]$Yes,
    [string]$Add = "",
    [string]$Remove = ""
)

$ErrorActionPreference = "Stop"

$DesiredModels = @(
    "qwen2.5-coder:14b",
    "qwen3:14b",
    "gpt-oss:20b",
    "gemma4:12b",
    "devstral-small-2:24b"
)

$OllamaBin = (Get-Command ollama -ErrorAction SilentlyContinue).Source
if (-not $OllamaBin) {
    $cand = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
    if (Test-Path $cand) { $OllamaBin = $cand }
}
if (-not $OllamaBin) {
    throw "Error: 'ollama' is not installed on this machine."
}

& $OllamaBin list *> $null
if ($LASTEXITCODE -ne 0) {
    throw "Error: Could not connect to Ollama server (OLLAMA_HOST=$($env:OLLAMA_HOST)). Start Ollama first and retry."
}

if ($Add) {
    Write-Host "[ADD] Pulling $Add..."
    if (-not $DryRun) { & $OllamaBin pull $Add }
    exit 0
}
if ($Remove) {
    Write-Host "[REMOVE] Deleting $Remove..."
    if (-not $DryRun) { & $OllamaBin rm $Remove }
    exit 0
}

$installed = & $OllamaBin list | Select-Object -Skip 1 | ForEach-Object {
    ($_ -split '\s+')[0]
} | Where-Object { $_ -and $_ -ne "NAME" } | Sort-Object -Unique

$kept = @($DesiredModels | Where-Object { $installed -contains $_ })
$missing = @($DesiredModels | Where-Object { $installed -notcontains $_ })
$extra = @($installed | Where-Object { $DesiredModels -notcontains $_ })

Write-Host "=== Ollama Model Sync Summary ==="
Write-Host "  Installed & desired (keep): $($kept.Count)"
foreach ($m in $kept) { Write-Host "    [OK]      $m" }
Write-Host "  Missing (to download):      $($missing.Count)"
foreach ($m in $missing) { Write-Host "    [PULL]    $m" }
Write-Host "  Extra (not in desired):     $($extra.Count)"
foreach ($m in $extra) { Write-Host "    [EXTRA]   $m" }
Write-Host ""

if ($DryRun) {
    Write-Host "[dry-run] No changes made."
    exit 0
}

if ($missing.Count -gt 0) {
    foreach ($m in $missing) {
        Write-Host ">>> Pulling $m..."
        & $OllamaBin pull $m
    }
} else {
    Write-Host "All desired models are already installed!"
}

if ($extra.Count -gt 0) {
    if ($Prune) {
        $doPrune = $Yes.IsPresent
        if (-not $doPrune) {
            $ans = Read-Host "Delete the $($extra.Count) extra model(s) listed above? [y/N]"
            if ($ans -match '^[Yy]$') { $doPrune = $true }
        }
        if ($doPrune) {
            foreach ($m in $extra) {
                Write-Host ">>> Removing $m..."
                & $OllamaBin rm $m
            }
        } else {
            Write-Host "Skipped deleting extra models."
        }
    } else {
        Write-Host "Tip: run '.\sync-ollama-models.ps1 -Prune' to remove extra models not in your list."
    }
}

Write-Host ""
Write-Host "Done! Current installed models:"
& $OllamaBin list
