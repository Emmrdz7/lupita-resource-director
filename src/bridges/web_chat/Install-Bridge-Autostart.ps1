<#
Installs a current-user, hidden logon readiness/start task from the sealed Bridge payload. It never changes
browser settings, logs in, refreshes evidence, or grants another profile.
After a full service/browser restart, enrolled own-profile markers recover only
the dedicated advisor routes. Missing markers or changed profiles remain blocked.
Chrome may still require its own Allow prompt; this task never bypasses it.
#>
[CmdletBinding(SupportsShouldProcess=$true)]
param(
    [Parameter(Mandatory=$true)][string]$Python,
    [Parameter(Mandatory=$true)][string]$Launcher,
    [Parameter(Mandatory=$true)][string]$ServiceConfig,
    [Parameter(Mandatory=$true)][string]$ServiceState,
    [string]$ExpectedSession
)
$ErrorActionPreference = 'Stop'
$startScript = Join-Path $PSScriptRoot 'Start-Bridge-Service.ps1'
foreach ($file in @($Python, $Launcher, $ServiceConfig, $startScript)) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
        throw "Required Bridge file is unavailable: $file"
    }
}
function ConvertTo-QuotedArgument([string]$Value) {
    if ($Value.IndexOfAny(@([char]34, [char]13, [char]10)) -ge 0) { throw 'Invalid argument character' }
    return '"' + $Value + '"'
}
$taskName = 'LupItA - Personal Bridges'
$description = 'LupItA owned Bridge service readiness; exact personal-profile enrollment, no automatic re-enrollment.'
$existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($existing -and $existing.Description -ne $description) {
    throw 'A task with this name belongs to another configuration; it was not replaced.'
}
$currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$arguments = '-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -File ' + (ConvertTo-QuotedArgument $startScript)
$arguments += ' -Python ' + (ConvertTo-QuotedArgument ([System.IO.Path]::GetFullPath($Python)))
$arguments += ' -Launcher ' + (ConvertTo-QuotedArgument ([System.IO.Path]::GetFullPath($Launcher)))
$arguments += ' -ServiceConfig ' + (ConvertTo-QuotedArgument ([System.IO.Path]::GetFullPath($ServiceConfig)))
$arguments += ' -ServiceState ' + (ConvertTo-QuotedArgument ([System.IO.Path]::GetFullPath($ServiceState)))
if ($ExpectedSession) { $arguments += ' -ExpectedSession ' + (ConvertTo-QuotedArgument $ExpectedSession) }
$action = New-ScheduledTaskAction -Execute (Get-Command powershell.exe).Source -Argument $arguments
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $currentUser
$principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
if ($PSCmdlet.ShouldProcess($taskName, 'Register hidden current-user Bridge readiness task')) {
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description $description -Force | Out-Null
    Write-Output "Installed $taskName. Durable enrolled routes reconnect without resending tasks. Chrome may require Allow after a new connection."
}
