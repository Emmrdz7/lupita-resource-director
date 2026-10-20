#Requires -Version 5.1
$ErrorActionPreference = 'Stop'
function Get-ImmutableControllerHash([string]$Path) {
    $digest = [System.Security.Cryptography.SHA256]::Create()
    $stream = [System.IO.File]::OpenRead($Path)
    try { return ([BitConverter]::ToString($digest.ComputeHash($stream))).Replace('-','').ToLowerInvariant() }
    finally { $stream.Dispose(); $digest.Dispose() }
}

$expectedManifestSha256 = '2722dfa864e3ecdb9571e3e26bbae33b69296aa32a6b9fa45a90b307ad4b1d4f'
$sourceBase = Join-Path $PSScriptRoot 'releases\v2-20261007-research-preflight-r12'
$manifestPath = Join-Path $sourceBase 'station-manifest.json'
if ((Get-ImmutableControllerHash $manifestPath) -ne $expectedManifestSha256) {
    throw 'STATION controller manifest integrity check failed.'
}
$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
$base = [IO.Path]::GetFullPath($sourceBase)
foreach ($entry in $manifest.files) {
    $relative = [string]$entry.path
    $target = [IO.Path]::GetFullPath((Join-Path $base $relative))
    if (-not $target.StartsWith($base + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Unsafe STATION manifest file path.'
    }
    $cursor = $base
    foreach ($part in @('.') + ($relative -split '[\\/]')) {
        $cursor = Join-Path $cursor $part
        if ((Get-Item -LiteralPath $cursor).Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw 'STATION source paths must not contain links.'
        }
    }
    if ((Get-ImmutableControllerHash $target) -ne [string]$entry.sha256) {
        throw "STATION controller source integrity check failed: $relative"
    }
}
$python = Get-Command python -ErrorAction Stop
& $python.Source -B (Join-Path $base 'station_entry.py') @args
exit $LASTEXITCODE
