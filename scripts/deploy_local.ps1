param(
    [string]$DeployDir = $env:RADAR_DEPLOY_DIR
)

$ErrorActionPreference = "Continue"

function Assert-LastExitCode {
    param([string]$StepName)
    if ($LASTEXITCODE -ne 0) {
        throw "$StepName failed with exit code $LASTEXITCODE"
    }
}

if ([string]::IsNullOrWhiteSpace($DeployDir)) {
    throw "DeployDir / RADAR_DEPLOY_DIR is not set."
}
if (-not (Test-Path $DeployDir)) {
    throw "Deploy directory does not exist: $DeployDir"
}
if (-not (Test-Path (Join-Path $DeployDir ".git"))) {
    throw "Deploy directory is not a Git repository: $DeployDir"
}

$venvPython = Join-Path $DeployDir ".venv\Scripts\python.exe"
$venvPip = Join-Path $DeployDir ".venv\Scripts\pip.exe"
$venvPytest = Join-Path $DeployDir ".venv\Scripts\pytest.exe"
if (-not (Test-Path $venvPython)) {
    throw "Virtual environment python not found: $venvPython"
}

Set-Location $DeployDir
Write-Output "==> Syncing main branch in $DeployDir..."
git fetch origin main
Assert-LastExitCode "git fetch origin main"
git checkout main
Assert-LastExitCode "git checkout main"
git pull --ff-only origin main
Assert-LastExitCode "git pull --ff-only origin main"

Write-Output "==> Updating dependencies..."
& $venvPip install -e ".[dev]" --quiet
Assert-LastExitCode "pip install -e .[dev]"

Write-Output "==> Running Windows test gate (pytest)..."
& $venvPytest -q
Assert-LastExitCode "pytest"

Write-Output "==> Stopping existing telegram-news-radar bot process(es)..."
function Get-RadarBotProcesses {
    Get-CimInstance Win32_Process | Where-Object {
        $_.Name -like "python*" -and
        $_.CommandLine -like "*telegram-news-radar*" -and
        $_.CommandLine -like "*app.main*"
    }
}

$existing = @(Get-RadarBotProcesses)
foreach ($proc in $existing) {
    Write-Output "Stopping PID $($proc.ProcessId)..."
    Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
}

for ($i = 0; $i -lt 16; $i++) {
    $remaining = @(Get-RadarBotProcesses)
    if ($remaining.Count -eq 0) {
        break
    }
    Start-Sleep -Milliseconds 500
}

$stillRunning = @(Get-RadarBotProcesses)
if ($stillRunning.Count -gt 0) {
    throw "Could not stop existing bot process(es): $(($stillRunning | ForEach-Object { $_.ProcessId }) -join ', ')"
}

Write-Output "==> Starting detached telegram-news-radar bot..."
$startup = New-CimInstance -ClassName Win32_ProcessStartup -Property @{ ShowWindow = [uint16]0 } -ClientOnly
$res = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
    CommandLine = "`"$venvPython`" -m app.main"
    CurrentDirectory = $DeployDir
    ProcessStartupInformation = $startup
}
if ($res.ReturnValue -ne 0) {
    throw "Failed to start bot process (Win32 ReturnValue=$($res.ReturnValue))"
}
Write-Output "Started detached launcher PID=$($res.ProcessId)"

Start-Sleep -Seconds 6
$live = @(Get-RadarBotProcesses)
if ($live.Count -eq 0) {
    throw "Bot process exited shortly after startup."
}
Write-Output "==> Verified running process(es): $(($live | ForEach-Object { $_.ProcessId }) -join ', ')"

$logFile = Join-Path $DeployDir "logs\radar.log"
if (Test-Path $logFile) {
    Write-Output "==> Recent logs/radar.log:"
    Get-Content $logFile -Tail 10
}
