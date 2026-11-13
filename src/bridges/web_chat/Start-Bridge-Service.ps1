param(
    [Parameter(Mandatory=$true)][string]$Python,
    [Parameter(Mandatory=$true)][string]$Launcher,
    [Parameter(Mandatory=$true)][string]$ServiceConfig,
    [Parameter(Mandatory=$true)][string]$ServiceState,
    [string]$ExpectedSession
)
$ErrorActionPreference = 'Stop'
foreach ($file in @($Python, $Launcher, $ServiceConfig)) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
        throw "Required Bridge file is unavailable: $file"
    }
}
$report = Join-Path ([System.IO.Path]::GetDirectoryName([System.IO.Path]::GetFullPath($ServiceState))) 'devtools-service-readiness.json'
$bridgeArgs = @('-u', $Launcher, '--config', $ServiceConfig, '--state', $ServiceState, '--ensure', '--report', $report)
# Durable own-profile enrollment supersedes volatile process session IDs. The
# launcher validates that binding against its original independent evidence.
$bindingFile = Join-Path ([System.IO.Path]::GetDirectoryName([System.IO.Path]::GetFullPath($ServiceState))) 'devtools-profile-binding.json'
if ($ExpectedSession -and -not (Test-Path -LiteralPath $bindingFile -PathType Leaf)) { $bridgeArgs += @('--expected-session', $ExpectedSession) }
& $Python @bridgeArgs
exit $LASTEXITCODE
