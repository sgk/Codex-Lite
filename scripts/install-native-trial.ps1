# Install a separate, offline test copy. Never changes the regular installation.
param([switch]$Update, [switch]$BuildOnly, [switch]$Restart, [switch]$WindowsOnly, [switch]$ReuseWindowsPython)

$ErrorActionPreference = "Stop"
if ($Restart -and (-not $Update -or $BuildOnly)) {
    throw "-Restart requires -Update and cannot be used with -BuildOnly."
}
if ($ReuseWindowsPython -and (-not $WindowsOnly -or -not $Update)) {
    throw "-ReuseWindowsPython requires -WindowsOnly and -Update."
}
$desktop = [Environment]::GetFolderPath("DesktopDirectory")
if (-not $desktop -or -not (Test-Path -LiteralPath $desktop -PathType Container)) {
    throw "Windows desktop directory not found."
}
$destination = Join-Path $desktop "Codex Lite Native Trial"
if ($WindowsOnly) {
    if (-not (Test-Path -LiteralPath (Join-Path $destination "isolated-trial") -PathType Leaf)) {
        throw "Install the trial container before adding the Windows-only edition."
    }
    $destination = Join-Path $destination "Windows Only"
}
if (Test-Path -LiteralPath $destination) {
    $installed = Get-Item -LiteralPath $destination -Force
    if ((-not $Update -and -not $BuildOnly) -or -not $installed.PSIsContainer -or
        $installed.LinkType -or
        -not (Test-Path -LiteralPath (Join-Path $destination "isolated-trial") -PathType Leaf)) {
        throw "The destination is not a trial installation eligible for update: $destination"
    }
} elseif ($Update) {
    throw "The trial installation was not found: $destination"
}
$repo = Split-Path -Parent (Split-Path -Parent $PSCommandPath)
$project = Join-Path $repo "windows\CodexLite\CodexLite.csproj"
$dotnet = Join-Path $env:ProgramFiles "dotnet\dotnet.exe"
$build = Join-Path ([IO.Path]::GetTempPath()) ("CodexLiteNativeTrial-" + [Guid]::NewGuid().ToString("N"))
& $dotnet build $project -c Release -o $build '-p:CloudSyncConfigPath='
if ($LASTEXITCODE -ne 0) {
    throw "Trial build failed. Output directory: $build"
}
if ($WindowsOnly) {
    if ($ReuseWindowsPython) {
        $installedRuntime = Join-Path $destination "windows-python"
        if (-not (Test-Path -LiteralPath (Join-Path $installedRuntime "python.exe") -PathType Leaf) -or
            (Get-FileHash -LiteralPath (Join-Path $destination "daemon\pyproject.toml")).Hash -ne
            (Get-FileHash -LiteralPath (Join-Path $build "daemon\pyproject.toml")).Hash) {
            throw "The installed Windows Python cannot be reused for this build."
        }
        Copy-Item -LiteralPath $installedRuntime -Destination (Join-Path $build "windows-python") -Recurse
    } else {
        & (Join-Path $repo "scripts\prepare-windows-python.ps1") -BuildDirectory $build
    }
    Copy-Item -LiteralPath (Join-Path $repo "windows-only-runtime.example.json") -Destination $build
    New-Item -ItemType File -Path (Join-Path $build "windows-only") | Out-Null
}
foreach ($required in @("CodexLite.exe", "CodexLite.dll", "run-daemon.sh", "daemon\pyproject.toml")) {
    if (-not (Test-Path -LiteralPath (Join-Path $build $required) -PathType Leaf)) {
        throw "Trial build output is missing: $required"
    }
}
if ($BuildOnly) {
    Write-Host "Built without changing the installed trial: $build"
    return
}
$trialExe = Join-Path $destination "CodexLite.exe"
if ($Update) {
    $runningTrial = @(Get-Process -Name CodexLite -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -eq $trialExe })
    if ($runningTrial) {
        if (-not $Restart) {
            throw "Close the trial client before updating it: $trialExe"
        }
        $ancestors = @{}
        $ancestorId = $PID
        while ($ancestorId -and -not $ancestors.ContainsKey($ancestorId)) {
            $procInfo = Get-CimInstance Win32_Process -Filter "ProcessId = $ancestorId"
            if (-not $procInfo) { break }
            $ancestors[$ancestorId] = $true
            $ancestorId = [int]$procInfo.ParentProcessId
        }
        foreach ($process in $runningTrial) {
            if ($ancestors.ContainsKey($process.Id)) {
                throw "The trial client is a parent of this installer. No files were replaced."
            }
        }
        foreach ($process in $runningTrial) {
            if (-not $process.HasExited -and (-not $process.CloseMainWindow() -or -not $process.WaitForExit(30000))) {
                throw "The trial client did not exit normally. No files were replaced."
            }
        }
    }
} else {
    New-Item -ItemType Directory -Path $destination | Out-Null
}
Get-ChildItem -LiteralPath $build | Where-Object {
    $_.Name -notin @("remote-agent", "cloud-sync.json", "cloud-sync.example.json", "remote-oauth.json", "remote-oauth.local.json", "windows-runtime.json", "windows-only-runtime.json")
} | ForEach-Object {
    Copy-Item -LiteralPath $_.FullName -Destination $destination -Recurse -Force
}
if (-not $Update) {
    New-Item -ItemType File -Path (Join-Path $destination "isolated-trial") | Out-Null
}
foreach ($required in @("CodexLite.exe", "CodexLite.dll", "run-daemon.sh", "daemon\codex_lite_daemon\app_server.py", "daemon\codex_lite_daemon\main.py")) {
    if ((Get-FileHash -LiteralPath (Join-Path $build $required)).Hash -ne
        (Get-FileHash -LiteralPath (Join-Path $destination $required)).Hash) {
        throw "Trial installation verification failed: $required"
    }
}
Write-Host "Installed and verified: $trialExe"
if ($Restart) {
    foreach ($forbidden in @("remote-agent", "cloud-sync.json", "remote-oauth.json", "remote-oauth.local.json")) {
        if (Test-Path -LiteralPath (Join-Path $destination $forbidden)) {
            throw "Unexpected cloud sync files in the trial. It was not started: $forbidden"
        }
    }
    $process = Start-Process -FilePath $trialExe -WorkingDirectory $destination -PassThru
    if (-not $process.WaitForInputIdle(15000) -or $process.HasExited) {
        throw "Files were updated, but the trial window did not start."
    }
    Write-Host "Trial client restarted (PID $($process.Id))."
}
