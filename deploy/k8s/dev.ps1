# Builds and runs the platform on the local Kubernetes cluster (Docker Desktop).
#   deploy/k8s/dev.ps1          rebuild and redeploy on every change, until Ctrl+C
#   deploy/k8s/dev.ps1 run      build and deploy once, then exit
#   deploy/k8s/dev.ps1 delete   remove it from the cluster (the data volume stays)
# Rerun it after changing .env: the settings are loaded when it starts.
param([ValidateSet("dev", "run", "delete")][string]$Mode = "dev")
$ErrorActionPreference = "Stop"
Set-Location (Resolve-Path "$PSScriptRoot/../..")
$kube = @("--context", "docker-desktop", "-n", "quant-platform")

function Read-DotEnv([string]$Path) {
    # Read the way Docker Compose does: the last value of a key wins, quotes are
    # removed, and an unquoted value ends at " #".
    $settings = [ordered]@{}
    foreach ($line in Get-Content $Path) {
        if ($line -notmatch '^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$') { continue }
        $value = $Matches[2].Trim()
        if ($value -match '^"(.*)"' -or $value -match "^'(.*)'") { $value = $Matches[1] }
        else { $value = ($value -replace '\s+#.*$', '').Trim() }
        $settings[$Matches[1]] = $value
    }
    $settings
}

if ($Mode -eq "delete") { skaffold delete; exit $LASTEXITCODE }
if (-not (Test-Path .env)) { throw ".env is missing in $(Get-Location); see README.md, 'Run on Kubernetes'." }
$settings = Read-DotEnv .env
if (-not $settings["TRADING_PLATFORM_API_TOKEN"]) { throw "Set TRADING_PLATFORM_API_TOKEN in .env." }
# Skaffold builds the dashboard with the token from the environment.
$env:TRADING_PLATFORM_API_TOKEN = $settings["TRADING_PLATFORM_API_TOKEN"]

kubectl --context docker-desktop get nodes *> $null
if ($LASTEXITCODE -ne 0) { throw "The docker-desktop cluster isn't running: turn on Kubernetes in Docker Desktop's settings." }

# The namespace and data volume live outside Skaffold, so removing the deployment
# (Ctrl+C, delete) keeps the data. The settings become the platform-env Secret.
kubectl --context docker-desktop apply -f deploy/k8s/namespace.yaml -f deploy/k8s/storage.yaml
$envFile = New-TemporaryFile
try {
    $settings.GetEnumerator() | ForEach-Object { "$($_.Key)=$($_.Value)" } | Set-Content -Encoding ascii $envFile
    $result = kubectl @kube create secret generic platform-env "--from-env-file=$envFile" --dry-run=client -o yaml | kubectl @kube apply -f -
    if ($LASTEXITCODE -ne 0) { throw "Couldn't save the settings from .env as a Secret." }
} finally { Remove-Item $envFile }
Write-Host $result
# Running pods read the Secret only when they start.
if ($result -match 'configured') { kubectl @kube rollout restart deployment *> $null }

switch ($Mode) {
    "dev" { skaffold dev --port-forward }
    "run" { skaffold run }
}
exit $LASTEXITCODE
