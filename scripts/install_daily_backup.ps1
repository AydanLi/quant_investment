[CmdletBinding()]
param(
    [string]$DatabasePath,
    [string]$BackupDirectory,
    [string]$TaskName = "Quant System daily database backup",
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
$timezoneId = (Get-TimeZone).Id
if ($timezoneId -ne "Eastern Standard Time") {
    throw "Daily backup requires an Eastern Standard Time trigger configuration. This host uses '$timezoneId'; configure the correct trigger before registration. The installer will not change the operating-system timezone."
}
if (-not $DatabasePath) {
    $DatabasePath = Join-Path $projectRoot "quant_research.db"
}
if (-not $BackupDirectory) {
    $BackupDirectory = Join-Path $projectRoot ".runtime\backups"
}
$databaseTarget = [IO.Path]::GetFullPath($DatabasePath)
$backupTarget = [IO.Path]::GetFullPath($BackupDirectory)
$pythonTarget = Join-Path $projectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $databaseTarget -PathType Leaf)) {
    throw "Backup source database does not exist: $databaseTarget"
}
if (-not (Test-Path -LiteralPath $pythonTarget -PathType Leaf)) {
    throw "The locked project environment is missing: $pythonTarget"
}
$taskArguments = '-m scripts.backup_database --source "{0}" --backup-directory "{1}"' -f $databaseTarget, $backupTarget
$proposal = [ordered]@{
    task_name = $TaskName
    timezone = $timezoneId
    time_et = "03:00"
    start_when_available = $true
    overlapping_runs = "IgnoreNew"
    database = $databaseTarget
    backup_directory = $backupTarget
    executable = $pythonTarget
    arguments = $taskArguments
    registered = $false
    offsite_copy_verified = $false
}
if ($DryRun) {
    $proposal | ConvertTo-Json
    exit 0
}
$action = New-ScheduledTaskAction -Execute $pythonTarget -Argument $taskArguments -WorkingDirectory $projectRoot
$trigger = New-ScheduledTaskTrigger -Daily -At "03:00"
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew
$userName = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
# S4U avoids storing a password. This is a local backup task, with no network access.
$principal = New-ScheduledTaskPrincipal -UserId $userName -LogonType S4U -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -ErrorAction Stop | Out-Null
$installedTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
if (-not $installedTask) {
    throw "Task registration did not produce a readable installed task."
}
$proposal.registered = $true
$proposal | ConvertTo-Json
