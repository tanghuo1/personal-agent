param(
    [switch]$Uninstall,
    [switch]$WhatIf,
    [string]$TaskName = "PersonalAgentDaemon",
    [string]$PythonPath = ""
)

# Register (or remove) a per-user scheduled task that starts the local daemon
# at logon. Safe to run repeatedly. Pure ASCII output for Windows PowerShell 5.1.

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$MainPy = Join-Path $RepoRoot "cli\main.py"
$CurrentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

if ($WhatIf) {
    if ($Uninstall) {
        Write-Output "Would unregister scheduled task '$TaskName' for $CurrentUser"
    } else {
        Write-Output "Would register scheduled task '$TaskName' for $CurrentUser (at logon)"
        Write-Output "Would run: <python> `"$MainPy`" serve (working directory: $RepoRoot)"
    }
    exit 0
}

if ($Uninstall) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -eq $existing) {
        Write-Output "Scheduled task '$TaskName' not found; nothing to uninstall."
        exit 0
    }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Output "Unregistered scheduled task '$TaskName'."
    exit 0
}

if ([string]::IsNullOrWhiteSpace($PythonPath)) {
    $venvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $venvPython) {
        $PythonPath = $venvPython
    } else {
        $cmd = Get-Command python.exe -ErrorAction SilentlyContinue
        if ($null -eq $cmd) {
            Write-Error "Python not found. Pass -PythonPath or create .venv first."
            exit 1
        }
        $PythonPath = $cmd.Source
    }
}

if (-not (Test-Path -LiteralPath $MainPy)) {
    Write-Error "cli\main.py not found under $RepoRoot"
    exit 1
}

$Arguments = "`"$MainPy`" serve"
$Action = New-ScheduledTaskAction -Execute $PythonPath -Argument $Arguments -WorkingDirectory $RepoRoot
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $CurrentUser
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1)
$Principal = New-ScheduledTaskPrincipal -UserId $CurrentUser -LogonType Interactive -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Principal $Principal `
    -Description "Start the Personal Agent local daemon at logon" `
    -Force | Out-Null

Write-Output "Registered scheduled task '$TaskName' for $CurrentUser."
Write-Output "Executable: $PythonPath"
Write-Output "Arguments: $Arguments"
exit 0
