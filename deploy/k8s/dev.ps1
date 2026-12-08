# Builds and runs the platform on the local Kubernetes cluster (Docker Desktop).
#   deploy/k8s/dev.ps1          rebuild and redeploy on every change, until Ctrl+C
#   deploy/k8s/dev.ps1 run      build and deploy once, then exit
#   deploy/k8s/dev.ps1 delete   remove it from the cluster (the data volume stays)
#   -Paper                      use the paper broker whatever .env says
#   -NewSignIn                  replace the Robinhood sign-in on the volume with yours
# Rerun it after changing .env: the settings are loaded when it starts.
param([ValidateSet("dev", "run", "delete")][string]$Mode = "dev", [switch]$Paper, [switch]$NewSignIn)
$ErrorActionPreference = "Stop"
Set-Location (Resolve-Path "$PSScriptRoot/../..")
$kube = @("--context", "docker-desktop", "-n", "quant-platform")

function Read-DotEnv([string]$Path) {
    # Read the way Docker Compose does: the last value of a key wins, quotes are
    # removed, and an unquoted value ends at " #". Empty values are left out, so
    # the code's defaults apply.
    $settings = [ordered]@{}
    foreach ($line in Get-Content $Path) {
        if ($line -notmatch '^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$') { continue }
        $value = $Matches[2].Trim()
        if ($value -match '^"(.*)"' -or $value -match "^'(.*)'") { $value = $Matches[1] }
        else { $value = ($value -replace '\s+#.*$', '').Trim() }
        $settings[$Matches[1]] = $value
    }
    foreach ($key in @($settings.Keys)) { if (-not $settings[$key]) { $settings.Remove($key) } }
    $settings
}

if ($Mode -eq "delete") { skaffold delete; exit $LASTEXITCODE }
if (-not (Test-Path .env)) { throw ".env is missing in $(Get-Location); see README.md, 'Run on Kubernetes'." }
$settings = Read-DotEnv .env
if (-not $settings["TRADING_PLATFORM_API_TOKEN"]) { throw "Set TRADING_PLATFORM_API_TOKEN in .env." }
if ($Paper) { $settings["TRADING_PLATFORM_BROKER_GATEWAY"] = "paper" }
$robinhood = $settings["TRADING_PLATFORM_BROKER_GATEWAY"] -in @("robinhood_mcp", "mcp", "robinhood")
# Set only for Robinhood: with a sign-in path set, market data tries Robinhood too.
if ($robinhood) { $settings["ROBINHOOD_MCP_REFRESH_TOKEN_PATH"] = "/data/robinhood_mcp.json" }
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

function Copy-RobinhoodSignIn {
    # The API and worker read the sign-in from the data volume. Copy it there only
    # when it is missing: Robinhood rotates the refresh token on every use, so the
    # copy on the volume is the newer one once the cluster has used it. -NewSignIn
    # replaces it, after signing in again.
    $local = Join-Path $HOME ".quant-agent-trading-platform/robinhood_mcp.json"
    if (-not (Test-Path $local)) {
        Write-Warning "No Robinhood sign-in at $local; run python -m trading_platform_api.broker.mcp.login first."
        return
    }
    @"
apiVersion: v1
kind: Pod
metadata: {name: copy-signin, namespace: quant-platform}
spec:
  restartPolicy: Never
  containers:
    - {name: copy, image: busybox:1.37, command: [sleep, "300"], volumeMounts: [{name: data, mountPath: /data}]}
  volumes:
    - {name: data, persistentVolumeClaim: {claimName: platform-data}}
"@ | kubectl --context docker-desktop apply -f - | Out-Null
    try {
        kubectl @kube wait --for=condition=Ready pod/copy-signin --timeout=120s | Out-Null
        if (-not $NewSignIn) {
            kubectl @kube exec copy-signin -- test -f /data/robinhood_mcp.json
            if ($LASTEXITCODE -eq 0) { return }
        }
        # kubectl cp reads "C:" as a pod name, so copy from inside the folder.
        Push-Location (Split-Path $local)
        try { kubectl @kube cp robinhood_mcp.json copy-signin:/data/robinhood_mcp.json }
        finally { Pop-Location }
        if ($LASTEXITCODE -eq 0) {
            kubectl @kube exec copy-signin -- sh -c "chown 10001 /data/robinhood_mcp.json && chmod 600 /data/robinhood_mcp.json"
        }
        if ($LASTEXITCODE -ne 0) { throw "Couldn't copy the Robinhood sign-in onto the data volume." }
        # Running pods keep the old sign-in in memory until they restart.
        if ($NewSignIn) { kubectl @kube rollout restart deployment *> $null }
        Write-Host "Copied the Robinhood sign-in onto the data volume."
    } finally { kubectl @kube delete pod copy-signin --wait=false | Out-Null }
}
if ($robinhood) { Copy-RobinhoodSignIn }

# Running pods read the Secret only when they start.
if ($result -match 'configured') { kubectl @kube rollout restart deployment *> $null }

switch ($Mode) {
    "dev" { skaffold dev --port-forward }
    "run" { skaffold run }
}
exit $LASTEXITCODE
