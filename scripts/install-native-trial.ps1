# Install a separate, offline test copy. Never changes the regular installation.
param([switch]$Update, [switch]$BuildOnly)

$ErrorActionPreference = "Stop"
$desktop = [Environment]::GetFolderPath("DesktopDirectory")
if (-not $desktop -or -not (Test-Path -LiteralPath $desktop -PathType Container)) {
    throw "Windows desktop directory not found."
}
$destination = Join-Path $desktop "Codex Lite Native Trial"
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
    $runningTrial = Get-Process -Name CodexLite -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -eq $trialExe }
    if ($runningTrial) {
        throw "Close the trial client before updating it: $trialExe"
    }
} else {
    New-Item -ItemType Directory -Path $destination | Out-Null
}
Get-ChildItem -LiteralPath $build | Where-Object {
    $_.Name -notin @("remote-agent", "cloud-sync.json", "cloud-sync.example.json", "remote-oauth.json", "remote-oauth.local.json", "windows-runtime.json")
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
