#Requires -Version 5.1
[CmdletBinding()]
param([string]$Conversation = '')
$ErrorActionPreference = 'Stop'
$projectRoot = 'D:\LupItA-Work\PERSONAL'
if (-not (Test-Path -LiteralPath $projectRoot)) { throw 'Project root not found.' }
$Host.UI.RawUI.WindowTitle = 'Personal AI'
Set-Location -LiteralPath $projectRoot
$env:AI_CONTROL_FRONT_DOOR = '1'
# Personal resumes its own dated continuity through the private lifecycle hook; no imported context snapshot.
$launcherArgs = @('-B', (Join-Path $PSScriptRoot 'session-runtime\session_launcher.py'), '--project', 'personal')
if ($Conversation) { $launcherArgs += @('--conversation', $Conversation) }
& (Get-Command python -ErrorAction Stop).Source @launcherArgs
exit $LASTEXITCODE
