# Alpha ML V3: offline readiness check and training on Windows (docs/intelligence/ML_V3.md).
# Needs only Python 3.12 (python.org or `py`). Standard library only: no pip install, no database, no network.
#   powershell -ExecutionPolicy Bypass -File tools\ml\train-offline.ps1 -Data C:\data\dataset-24h.jsonl
param(
    [Parameter(Mandatory = $true)][string]$Data,
    [string]$Registry = "",
    [int]$Folds = 4,
    [double]$EmbargoHours = 6
)
$ErrorActionPreference = "Stop"
$backend = Join-Path (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)) "backend"
$Data = (Resolve-Path $Data).Path
if (-not $Registry) { $Registry = Join-Path (Split-Path -Parent $Data) "ml-registry" }

$py = (Get-Command py -ErrorAction SilentlyContinue)
if ($py) { $exe = "py"; $pre = @("-3.12") } else { $exe = "python"; $pre = @() }

Push-Location $backend
try {
    Write-Host "== readiness" -ForegroundColor Cyan
    & $exe @pre -m app.intel.ml readiness --data $Data
    Write-Host "== train (refused while NOT_READY)" -ForegroundColor Cyan
    & $exe @pre -m app.intel.ml train --data $Data --registry $Registry --folds $Folds --embargo-hours $EmbargoHours
    $code = $LASTEXITCODE
    if ($code -eq 2) { Write-Host "Not trained: readiness is NOT_READY (see blockers above)." -ForegroundColor Yellow }
    elseif ($code -eq 0) { Write-Host "Registry: $Registry" -ForegroundColor Green }
    exit $code
}
finally { Pop-Location }
