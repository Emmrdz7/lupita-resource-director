param(
    [ValidateSet('Verify','Install','Rollback')][string]$Action = 'Verify',
    [ValidateSet('rpminc','personal','station','template')][string]$Target,
    [string]$ControllerRoot,
    [string]$ConfigRoot,
    [string]$Receipt,
    [switch]$SessionStopped
)
$ErrorActionPreference = 'Stop'
$releaseRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$manifest = Get-Content -Raw -LiteralPath (Join-Path $releaseRoot 'manifest.json') | ConvertFrom-Json

function Get-Sha256([string]$Path) {
    $stream = [IO.File]::OpenRead($Path)
    try {
        $sha = [Security.Cryptography.SHA256]::Create()
        try { return ([BitConverter]::ToString($sha.ComputeHash($stream))).Replace('-', '').ToLowerInvariant() }
        finally { $sha.Dispose() }
    }
    finally { $stream.Dispose() }
}

function Assert-Package {
    foreach ($file in $manifest.files) {
        $source = [IO.Path]::GetFullPath((Join-Path $releaseRoot $file.source))
        if (-not $source.StartsWith($releaseRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) { throw 'Package path escaped release root.' }
        if ((Get-Sha256 $source) -ne $file.sha256) { throw "Package hash mismatch: $($file.source)" }
    }
}

Assert-Package
if ($Action -eq 'Verify') {
    [pscustomobject]@{ release=$manifest.release; files=$manifest.files.Count; activation=$manifest.activation; verified=$true } | ConvertTo-Json
    exit 0
}
if (-not $Target) { throw 'Target is required for Install/Rollback.' }
if (-not $SessionStopped) { throw 'Active sessions are not modified. Stop the exact target session and pass -SessionStopped.' }
if ($Target -eq 'template') { throw 'Template is maintained in source; use the staged source replica and review it before promotion.' }
if (-not $ControllerRoot -or -not $ConfigRoot) { throw 'Exact ControllerRoot and isolated ConfigRoot are required; this package does not guess installation paths.' }
$controller = [IO.Path]::GetFullPath($ControllerRoot)
$config = [IO.Path]::GetFullPath($ConfigRoot)
if (-not [IO.Path]::IsPathRooted($controller) -or -not [IO.Path]::IsPathRooted($config)) { throw 'Deployment roots must be absolute.' }
if ($controller -eq $config) { throw 'ControllerRoot and isolated ConfigRoot must be distinct.' }

if ($Action -eq 'Install') {
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $backupRoot = Join-Path $config "jev-release-backups\$($manifest.release)-$stamp"
    $entries = @()
    foreach ($file in $manifest.files) {
        $base = if ($file.destination.StartsWith('config/')) { $config } else { $controller }
        $relative = $file.destination.Substring($file.destination.IndexOf('/') + 1).Replace('/', [IO.Path]::DirectorySeparatorChar)
        $destination = [IO.Path]::GetFullPath((Join-Path $base $relative))
        if (-not $destination.StartsWith($base + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) { throw 'Destination escaped its isolated root.' }
        $backup = Join-Path $backupRoot $file.destination.Replace('/', [IO.Path]::DirectorySeparatorChar)
        $existed = Test-Path -LiteralPath $destination
        if ($existed) { New-Item -ItemType Directory -Force -Path (Split-Path -Parent $backup) | Out-Null; Copy-Item -LiteralPath $destination -Destination $backup }
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $destination) | Out-Null
        Copy-Item -LiteralPath (Join-Path $releaseRoot $file.source) -Destination $destination
        $entries += [pscustomobject]@{ destination=$destination; installed_sha256=$file.sha256; existed=$existed; backup=if($existed){$backup}else{$null} }
    }
    $receiptPath = Join-Path $backupRoot 'receipt.json'
    [pscustomobject]@{ release=$manifest.release; target=$Target; activation=$false; entries=$entries } | ConvertTo-Json -Depth 6 | Set-Content -Encoding utf8 -LiteralPath $receiptPath
    [pscustomobject]@{ status='staged-disabled'; receipt=$receiptPath; activation=$false } | ConvertTo-Json
    exit 0
}

if (-not $Receipt) { throw 'Receipt is required for rollback.' }
$saved = Get-Content -Raw -LiteralPath $Receipt | ConvertFrom-Json
if ($saved.release -ne $manifest.release -or $saved.target -ne $Target) { throw 'Rollback receipt does not match release/target.' }
foreach ($entry in $saved.entries) {
    if (-not (Test-Path -LiteralPath $entry.destination)) { throw "Installed file missing: $($entry.destination)" }
    $current = Get-Sha256 $entry.destination
    if ($current -ne $entry.installed_sha256) { throw "Refusing to overwrite a file changed after staging: $($entry.destination)" }
    if ($entry.existed) { Copy-Item -LiteralPath $entry.backup -Destination $entry.destination -Force }
    else { Remove-Item -LiteralPath $entry.destination -Force }
}
[pscustomobject]@{ status='rolled-back'; target=$Target; receipt=$Receipt } | ConvertTo-Json
