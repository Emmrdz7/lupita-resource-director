#Requires -Version 5.1
$ErrorActionPreference = 'Stop'
$manifestPath = Join-Path $PSScriptRoot 'manifest.json'
if (-not (Test-Path -LiteralPath $manifestPath)) { throw 'Bridge manifest missing; source integrity cannot be verified.' }
if (Test-Path -LiteralPath $manifestPath) {
    $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
    foreach ($entry in $manifest.files) {
        $target = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot $entry.path))
        if (-not $target.StartsWith($PSScriptRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) { throw 'Unsafe bridge manifest path.' }
        if ((Get-Item -LiteralPath $target).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Bridge source links are unsupported.' }
        $bridgeHasher = [Security.Cryptography.SHA256]::Create()
        $bridgeSourceStream = [IO.File]::OpenRead($target)
        try { $bridgeActualHash = [BitConverter]::ToString($bridgeHasher.ComputeHash($bridgeSourceStream)).Replace('-', '').ToLowerInvariant() }
        finally { $bridgeSourceStream.Dispose(); $bridgeHasher.Dispose() }
        if ($bridgeActualHash -ne $entry.sha256) { throw ('Bridge integrity failed: ' + $entry.path) }
    }
}
$python = (Get-Command python -ErrorAction Stop).Source
& $python -B (Join-Path $PSScriptRoot 'web_chat_bridge.py') @args
exit $LASTEXITCODE
