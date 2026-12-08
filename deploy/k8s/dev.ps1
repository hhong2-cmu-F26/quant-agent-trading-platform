# Builds and runs the platform on the local Kubernetes cluster (Docker Desktop).
#   deploy/k8s/dev.ps1          rebuild and redeploy on every change, until Ctrl+C
#   deploy/k8s/dev.ps1 run      build and deploy once, then exit
#   deploy/k8s/dev.ps1 delete   remove it from the cluster (the data volume stays)
param([ValidateSet("dev", "run", "delete")][string]$Mode = "dev")
$ErrorActionPreference = "Stop"
Set-Location (Resolve-Path "$PSScriptRoot/../..")

if (-not (Test-Path .env)) { throw ".env is missing in $(Get-Location); see README.md, 'Run on Kubernetes'." }
# Skaffold doesn't read .env itself; the dashboard build needs the API token from it.
Get-Content .env | Where-Object { $_ -match '^\s*[A-Za-z_][A-Za-z0-9_]*\s*=' } | ForEach-Object {
    $key, $value = $_ -split '=', 2
    Set-Item "env:$($key.Trim())" $value.Trim().Trim('"').Trim("'")
}
if (-not $env:TRADING_PLATFORM_API_TOKEN) { throw "Set TRADING_PLATFORM_API_TOKEN in .env." }

kubectl --context docker-desktop get nodes *> $null
if ($LASTEXITCODE -ne 0) { throw "The docker-desktop cluster isn't running: turn on Kubernetes in Docker Desktop's settings." }

switch ($Mode) {
    "dev" { skaffold dev --port-forward }
    "run" { skaffold run }
    "delete" { skaffold delete }
}
