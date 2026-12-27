<#
.SYNOPSIS
    Fast read-only Windows diagnostic for Fleet v2 (Ollama, Node Agent, ZeroTier, Token, OpenCode).
#>
$ErrorActionPreference = "Continue"

Write-Host "=== 1. ZEROTIER / NETWORK ==="
ipconfig | Select-String -Pattern "ZeroTier|IPv4 Address" -Context 0,3

Write-Host ""
Write-Host "=== 2. OLLAMA PROCESSES ==="
$procs = Get-Process -Name "ollama*" -ErrorAction SilentlyContinue
if ($procs) { $procs | Select-Object Name, Id, WorkingSet64 | Format-Table -AutoSize }
else { Write-Host "(no ollama process running)" }

Write-Host ""
Write-Host "=== 3. LISTENING PORTS (11434 & 9100) ==="
netstat -ano | Select-String -Pattern ":(11434|9100)\s+"

Write-Host ""
Write-Host "=== 4. DIRECT OLLAMA HTTP PROBE ==="
Write-Host "OLLAMA_HOST env: $($env:OLLAMA_HOST)"
try {
    $resp = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 2
    $names = ($resp.models | ForEach-Object { $_.name }) -join ", "
    Write-Host "  GET http://127.0.0.1:11434/api/tags -> [$names]"
} catch {
    Write-Host "  GET http://127.0.0.1:11434/api/tags -> FAILED ($($_.Exception.Message))"
}

Write-Host ""
Write-Host "=== 5. LOCAL NODE AGENT /v1/status ==="
try {
    $st = Invoke-RestMethod -Uri "http://127.0.0.1:9100/v1/status?peers=0" -TimeoutSec 2
    Write-Host "  node_id: $($st.node_id) | ollama: $($st.ollama.service_state) | models: $($st.ollama.installed_models -join ', ')"
} catch {
    Write-Host "  FAILED to reach http://127.0.0.1:9100 ($($_.Exception.Message))"
}

Write-Host ""
Write-Host "=== 6. TOKEN & OPENCODE CONFIG ==="
$tok = Join-Path $HOME ".config\fleet-v2\node.token"
$oc = Join-Path $HOME ".config\opencode\opencode.json"
Write-Host "node.token:    $(if (Test-Path $tok) { 'PRESENT' } else { 'MISSING' }) ($tok)"
Write-Host "opencode.json: $(if (Test-Path $oc) { 'PRESENT' } else { 'MISSING' }) ($oc)"
