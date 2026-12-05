param([string]$DataHome = '', [switch]$KeepMetaTube, [int]$MetaTubePort = 16666)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

function Stop-MetaTubeIfRunning {
    param([int]$TargetPort)
    $metaProcs = Get-Process -Name 'metatube-server-windows-amd64' -ErrorAction SilentlyContinue
    if ($metaProcs) {
        $metaProcs | Stop-Process -Force
        Write-Host "MetaTube stopped (PID: $($metaProcs.Id -join ', '))."
        return
    }
    $listen = Get-NetTCPConnection -LocalPort $TargetPort -State Listen -ErrorAction SilentlyContinue
    if ($listen) {
        Write-Host "Port $TargetPort is held by a non-native process (e.g. Docker); left running."
    } else {
        Write-Host 'MetaTube is not running.'
    }
}

$taskWorkspace = [IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot))
$taskData = if ($DataHome) { [IO.Path]::GetFullPath($DataHome) } else { Join-Path $taskWorkspace '.piktidy' }
$taskLegacy = [IO.Path]::GetFullPath((Join-Path (Split-Path -Parent $taskWorkspace) 'PikTidy'))
if ($taskData -eq $taskLegacy -or $taskData.StartsWith($taskLegacy + '\', [StringComparison]::OrdinalIgnoreCase)) {
    throw 'The original PikTidy directory is read-only.'
}
$taskPython = Join-Path $taskWorkspace '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $taskPython)) { throw 'The independent Python environment is missing; the process was left running.' }
$env:PYTHONUTF8 = '1'
$taskResolvedData = & $taskPython (Join-Path $PSScriptRoot 'runtime_paths.py') $taskData
if ($LASTEXITCODE -ne 0) { throw 'PikTidy paths were not accepted; no process record was changed.' }
$taskData = [string]$taskResolvedData
$taskRecordPath = Join-Path $taskData 'running.json'
if (-not (Test-Path -LiteralPath $taskRecordPath)) {
    Write-Host 'No running PikTidy v2 record was found.'
    if (-not $KeepMetaTube) { Stop-MetaTubeIfRunning -TargetPort $MetaTubePort }
    exit 0
}
$taskRecord = Get-Content -Raw -LiteralPath $taskRecordPath | ConvertFrom-Json
if ([IO.Path]::GetFullPath($taskRecord.workspace) -ne $taskWorkspace) { throw 'The process record belongs to another workspace.' }
if ($taskRecord.data_home -and [IO.Path]::GetFullPath($taskRecord.data_home) -ne $taskData) { throw 'The process record belongs to another data directory.' }
$taskProcess = Get-CimInstance Win32_Process -Filter "ProcessId = $([int]$taskRecord.pid)" -ErrorAction SilentlyContinue
if ($taskProcess -and $taskRecord.process_started -and
    $taskRecord.process_started -eq $taskProcess.CreationDate.ToUniversalTime().ToString('o') -and
    $taskProcess.CommandLine -match '(?:-m\s+piktidy_v2\s+serve)' -and $taskProcess.CommandLine -match "--port\s+$([int]$taskRecord.port)(?:\s|$)") {
    Stop-Process -Id ([int]$taskRecord.pid)
    Write-Host 'PikTidy v2 stopped. Saved tasks will resume next time.'
} elseif ($taskProcess) {
    throw 'The process ID now belongs to another application; it was left running.'
}
Remove-Item -LiteralPath $taskRecordPath
if (-not $KeepMetaTube) { Stop-MetaTubeIfRunning -TargetPort $MetaTubePort }
