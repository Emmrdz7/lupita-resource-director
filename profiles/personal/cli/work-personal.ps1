#Requires -Version 5.1
$ErrorActionPreference = 'Stop'
function Get-ImmutableControllerHash([string]$Path) {
    $digest = [System.Security.Cryptography.SHA256]::Create()
    $stream = [System.IO.File]::OpenRead($Path)
    try { return ([BitConverter]::ToString($digest.ComputeHash($stream))).Replace('-','').ToLowerInvariant() }
    finally { $stream.Dispose(); $digest.Dispose() }
}

$expectedManifestSha256 = 'a0d4fb624d47e10e12d1b3f83bb1bc3927000d1ceaee79d4357a20498526ff3c'
$sourceBase = Join-Path $PSScriptRoot 'releases\v2-20261007-research-preflight-r12'
$manifestPath = Join-Path $sourceBase 'personal-manifest.json'
if ((Get-ImmutableControllerHash $manifestPath) -ne $expectedManifestSha256) {
    throw 'PERSONAL controller manifest integrity check failed.'
}
$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
$base = [IO.Path]::GetFullPath($sourceBase)
foreach ($entry in $manifest.files) {
    $relative = [string]$entry.path
    $target = [IO.Path]::GetFullPath((Join-Path $base $relative))
    if (-not $target.StartsWith($base + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Unsafe PERSONAL manifest file path.'
    }
    $cursor = $base
    foreach ($part in @('.') + ($relative -split '[\\/]')) {
        $cursor = Join-Path $cursor $part
        if ((Get-Item -LiteralPath $cursor).Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw 'PERSONAL source paths must not contain links.'
        }
    }
    if ((Get-ImmutableControllerHash $target) -ne [string]$entry.sha256) {
        throw "PERSONAL controller source integrity check failed: $relative"
    }
}
$python = Get-Command python -ErrorAction Stop
& $python.Source -B (Join-Path $base 'personal_entry.py') @args
exit $LASTEXITCODE
