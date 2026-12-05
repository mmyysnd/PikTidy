param(
    [int]$Port = 8090,
    [switch]$NoBrowser,
    [switch]$Foreground,
    [switch]$NoImport,
    [switch]$NoMetaTube,
    [string]$DataHome = '',
    [string]$MetaTubeDir = '',
    [int]$MetaTubePort = 0,
    [string]$MetaTubeToken = ''
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

function Test-LocalPortListening {
    param([int]$TargetPort)
    $conn = Get-NetTCPConnection -LocalPort $TargetPort -State Listen -ErrorAction SilentlyContinue
    if ($conn) { return $true }
    $listeners = [System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
    return @($listeners | Where-Object { $_.Port -eq $TargetPort }).Count -gt 0
}

function Ensure-MetaTubeStarted {
    param(
        [string]$Dir,
        [int]$TargetPort,
        [string]$Token
    )
    if (Test-LocalPortListening -TargetPort $TargetPort) {
        Write-Host "MetaTube is already running: http://127.0.0.1:$TargetPort"
        return
    }
    $metaExe = Join-Path $Dir 'metatube-server-windows-amd64.exe'
    $metaDb = Join-Path $Dir 'config\metatube.db'
    if (-not (Test-Path -LiteralPath $metaExe)) {
        Write-Warning "MetaTube executable not found ($metaExe); continuing without MetaTube."
        return
    }
    $metaLogs = Join-Path $Dir 'logs'
    New-Item -ItemType Directory -Force -Path $metaLogs | Out-Null
    $outLog = Join-Path $metaLogs 'metatube.out.log'
    $errLog = Join-Path $metaLogs 'metatube.err.log'
    $prevGinMode = $env:GIN_MODE
    $env:GIN_MODE = 'release'
    try {
        Write-Host "Starting MetaTube (port $TargetPort)..."
        $metaArgs = @('-bind', '0.0.0.0', '-port', "$TargetPort", '-dsn', $metaDb, '-db-auto-migrate')
        if ($Token) { $metaArgs += @('-token', $Token) }
        $metaProc = Start-Process -FilePath $metaExe `
            -ArgumentList $metaArgs `
            -WorkingDirectory $Dir `
            -WindowStyle Hidden `
            -RedirectStandardOutput $outLog `
            -RedirectStandardError $errLog `
            -PassThru
    } finally {
        if ($null -eq $prevGinMode) { Remove-Item Env:GIN_MODE -ErrorAction SilentlyContinue } else { $env:GIN_MODE = $prevGinMode }
    }
    $deadline = [DateTime]::UtcNow.AddSeconds(15)
    do {
        Start-Sleep -Milliseconds 400
        if ($metaProc.HasExited) {
            Write-Warning "MetaTube exited early (exit code $($metaProc.ExitCode)). Check $errLog"
            return
        }
        if (Test-LocalPortListening -TargetPort $TargetPort) {
            Write-Host "MetaTube is ready: http://127.0.0.1:$TargetPort (PID: $($metaProc.Id))"
            return
        }
    } while ([DateTime]::UtcNow -lt $deadline)
    Write-Warning "MetaTube started (PID: $($metaProc.Id)) but port $TargetPort did not become ready within 15s. Check $errLog"
}

$taskWorkspace = [IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot))
$taskData = if ($DataHome) { [IO.Path]::GetFullPath($DataHome) } else { Join-Path $taskWorkspace '.piktidy' }
$taskLegacy = [IO.Path]::GetFullPath((Join-Path (Split-Path -Parent $taskWorkspace) 'PikTidy'))
if ($taskData -eq $taskLegacy -or $taskData.StartsWith($taskLegacy + '\', [StringComparison]::OrdinalIgnoreCase)) {
    throw 'The original PikTidy directory is read-only. Choose a separate data directory.'
}
$taskPython = Join-Path $taskWorkspace '.venv\Scripts\python.exe'
$taskWeb = Join-Path $taskWorkspace 'web'
$taskUrl = "http://127.0.0.1:$Port"
$env:PYTHONUTF8 = '1'
$env:PIKTIDY_HOME = $taskData
$env:PIKTIDY_DATA_DIR = Join-Path $taskData 'data'
$env:PIKTIDY_KEY_FILE = Join-Path $taskData 'keys\master.key'
Set-Location -LiteralPath $taskWorkspace

$taskPathPython = if (Test-Path -LiteralPath $taskPython) { $taskPython } else {
    $taskLauncher = Get-Command py -ErrorAction SilentlyContinue
    if (-not $taskLauncher) { throw 'Install Python 3.12 or newer, then run this script again.' }
    $taskLauncher.Source
}
$taskResolvedData = & $taskPathPython (Join-Path $PSScriptRoot 'runtime_paths.py') $taskData
if ($LASTEXITCODE -ne 0) { throw 'PikTidy paths were not accepted; no service files were written.' }
$taskData = [string]$taskResolvedData
$env:PIKTIDY_HOME = $taskData
$env:PIKTIDY_DATA_DIR = Join-Path $taskData 'data'
$env:PIKTIDY_KEY_FILE = Join-Path $taskData 'keys\master.key'
$taskRecordPath = Join-Path $taskData 'running.json'

if (-not $NoMetaTube) {
    $localMetaConfig = $null
    $localMetaConfigPath = Join-Path $taskData 'metatube.local.json'
    if (Test-Path -LiteralPath $localMetaConfigPath) {
        try {
            $localMetaConfig = Get-Content -Raw -LiteralPath $localMetaConfigPath | ConvertFrom-Json
        } catch {
            Write-Warning "Failed to read $localMetaConfigPath; ignoring local MetaTube config."
        }
    }
    if (-not $MetaTubeDir) {
        $MetaTubeDir = if ($env:PIKTIDY_METATUBE_DIR) { $env:PIKTIDY_METATUBE_DIR } elseif ($localMetaConfig -and $localMetaConfig.dir) { [string]$localMetaConfig.dir } else { '' }
    }
    if ($MetaTubePort -le 0) {
        $MetaTubePort = if ($env:PIKTIDY_METATUBE_PORT) { [int]$env:PIKTIDY_METATUBE_PORT } elseif ($localMetaConfig -and $localMetaConfig.port) { [int]$localMetaConfig.port } else { 16666 }
    }
    if (-not $MetaTubeToken) {
        $MetaTubeToken = if ($env:PIKTIDY_METATUBE_TOKEN) { $env:PIKTIDY_METATUBE_TOKEN } elseif ($localMetaConfig -and $localMetaConfig.token) { [string]$localMetaConfig.token } else { '' }
    }
    if ($MetaTubeDir) {
        Ensure-MetaTubeStarted -Dir $MetaTubeDir -TargetPort $MetaTubePort -Token $MetaTubeToken
    }
}

$existing = $null
try {
    $existing = Invoke-RestMethod -Uri "$taskUrl/healthz" -TimeoutSec 2
} catch { }
if ($existing) {
    $taskRecord = if (Test-Path -LiteralPath $taskRecordPath) { Get-Content -Raw -LiteralPath $taskRecordPath | ConvertFrom-Json } else { $null }
    $taskExistingProcess = Get-CimInstance Win32_Process -Filter "ProcessId = $([int]$existing.pid)" -ErrorAction SilentlyContinue
    $taskMatches = $existing.product -eq 'PikTidy v2' -and $taskRecord -and $taskExistingProcess -and
        $taskRecord.pid -eq $existing.pid -and $taskRecord.port -eq $Port -and
        $taskRecord.workspace -eq $taskWorkspace -and $taskRecord.data_home -eq $taskData -and
        $taskRecord.process_started -eq $taskExistingProcess.CreationDate.ToUniversalTime().ToString('o')
    if ($taskMatches) {
        if (-not $NoBrowser) { Start-Process $taskUrl }
        Write-Host "PikTidy v2 is already running: $taskUrl"
        exit 0
    }
    throw "Port $Port is used by another application or data directory. Run this script with a different -Port."
}

if (-not (Test-Path -LiteralPath $taskPython)) {
    Write-Host 'Preparing an independent Python environment...'
    $pythonLauncher = Get-Command py -ErrorAction SilentlyContinue
    if (-not $pythonLauncher) { throw 'Install Python 3.12 or newer, then run this script again.' }
    & $pythonLauncher.Source -3 -m venv (Join-Path $taskWorkspace '.venv')
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the Python environment.' }
}
& $taskPython (Join-Path $PSScriptRoot 'check_runtime.py')
if ($LASTEXITCODE -ne 0) {
    Write-Host 'Installing PikTidy dependencies...'
    & $taskPython -m pip install --disable-pip-version-check -r (Join-Path $taskWorkspace 'requirements.lock')
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed; check your internet connection.' }
    & $taskPython -m pip install --disable-pip-version-check --no-deps -e $taskWorkspace
    if ($LASTEXITCODE -ne 0) { throw 'PikTidy installation failed.' }
}

$taskIndex = Join-Path $taskWeb 'dist\index.html'
$needsBuild = -not (Test-Path -LiteralPath $taskIndex)
if (-not $needsBuild) {
    $builtAt = (Get-Item -LiteralPath $taskIndex).LastWriteTimeUtc
    $sources = @(Get-ChildItem -File -Recurse -LiteralPath (Join-Path $taskWeb 'src'))
    $sources += @(Get-ChildItem -File -Recurse -LiteralPath (Join-Path $taskWeb 'public'))
    $sources += @('package.json', 'package-lock.json', 'index.html', 'tsconfig.json', 'vite.config.ts') | ForEach-Object { Get-Item -LiteralPath (Join-Path $taskWeb $_) }
    $needsBuild = @($sources | Where-Object { $_.LastWriteTimeUtc -gt $builtAt }).Count -gt 0
}
if ($needsBuild) {
    $taskNpm = Get-Command npm.cmd -ErrorAction SilentlyContinue
    if (-not $taskNpm) { throw 'Install Node.js 24 LTS to build the interface.' }
    if (-not (Test-Path -LiteralPath (Join-Path $taskWeb 'node_modules'))) {
        & $taskNpm.Source --prefix $taskWeb ci
        if ($LASTEXITCODE -ne 0) { throw 'Interface dependencies could not be installed.' }
    }
    & $taskNpm.Source --prefix $taskWeb run build
    if ($LASTEXITCODE -ne 0) { throw 'The interface build failed.' }
}

$serveArguments = @('-m', 'piktidy_v2', 'serve', '--port', "$Port")
if ($NoImport) { $serveArguments += '--no-import' }
if ($Foreground) {
    if (-not $NoBrowser) { $serveArguments += '--open' }
    & $taskPython @serveArguments
    exit $LASTEXITCODE
}

$taskLogs = Join-Path $taskData 'logs'
New-Item -ItemType Directory -Force -Path $taskLogs | Out-Null
$taskProcess = Start-Process -FilePath $taskPython -ArgumentList $serveArguments -WorkingDirectory $taskWorkspace -WindowStyle Hidden -RedirectStandardOutput (Join-Path $taskLogs 'server.log') -RedirectStandardError (Join-Path $taskLogs 'server-error.log') -PassThru
$startupDeadline = [DateTime]::UtcNow.AddSeconds(40)
$ready = $false
do {
    Start-Sleep -Milliseconds 400
    try {
        $health = Invoke-RestMethod -Uri "$taskUrl/healthz" -TimeoutSec 2
        if ($health.product -eq 'PikTidy v2') { $ready = $true }
    } catch { }
    if ($ready) { break }
} while ([DateTime]::UtcNow -lt $startupDeadline)
if (-not $ready) { throw "PikTidy did not start. Read $taskLogs\server-error.log for the reason." }
$taskServerProcess = Get-CimInstance Win32_Process -Filter "ProcessId = $([int]$health.pid)"
if (-not $taskServerProcess -or ($taskServerProcess.ProcessId -ne $taskProcess.Id -and $taskServerProcess.ParentProcessId -ne $taskProcess.Id)) {
    throw 'The responding server was not started by this launcher.'
}
@{ pid = $health.pid; launcher_pid = $taskProcess.Id; process_started = $taskServerProcess.CreationDate.ToUniversalTime().ToString('o'); port = $Port; workspace = $taskWorkspace; data_home = $taskData } | ConvertTo-Json | Set-Content -Encoding UTF8 -LiteralPath $taskRecordPath
if (-not $NoBrowser) { Start-Process $taskUrl }
Write-Host "PikTidy v2 is ready: $taskUrl"
