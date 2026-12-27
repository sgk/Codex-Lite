param([Parameter(Mandatory)][string]$InstallationDirectory)

$ErrorActionPreference = "Stop"
$root = Join-Path ([IO.Path]::GetTempPath()) ("CLW-" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory -Path $root | Out-Null
$project = Join-Path $root "project"
New-Item -ItemType Directory -Path $project | Out-Null
[IO.File]::WriteAllText((Join-Path $project "hello.txt"), "native smoke test")
[IO.File]::WriteAllText((Join-Path $root "outside.txt"), "outside")
New-Item -ItemType Junction -Path (Join-Path $project "escape") -Target $root | Out-Null

function Start-StandaloneDaemon {
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = Join-Path $InstallationDirectory "windows-python\python.exe"
    $info.WorkingDirectory = Join-Path $InstallationDirectory "daemon"
    $info.Arguments = "-s -E -X utf8 -m codex_lite_daemon.main"
    $info.UseShellExecute = $false
    $info.RedirectStandardInput = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.CreateNoWindow = $true
    foreach ($key in @($info.EnvironmentVariables.Keys)) {
        if ($key -like "CODEX_LITE_*") { $info.EnvironmentVariables.Remove($key) }
    }
    $info.EnvironmentVariables["CODEX_LITE_APP_DATA_DIR"] = $root
    $info.EnvironmentVariables["CODEX_LITE_DATABASE"] = Join-Path $root "test.db"
    $info.EnvironmentVariables["CODEX_LITE_RUN_LOG_DIR"] = Join-Path $root "runs"
    $info.EnvironmentVariables["CODEX_LITE_CODEX_HOME"] = Join-Path $root "codex"
    $info.EnvironmentVariables["CODEX_LITE_CODEX_SQLITE_HOME"] = Join-Path $root "codex-sql"
    $info.EnvironmentVariables["CODEX_LITE_CONFIG"] = Join-Path $root "config.toml"
    $info.EnvironmentVariables["CODEX_LITE_WINDOWS_RUNTIME_CONFIG"] = Join-Path $root "runtime.json"
    return [Diagnostics.Process]::Start($info)
}

function Read-Ready($process) {
    $first = $process.StandardOutput.ReadLineAsync()
    if (-not $first.Wait(20000) -or [string]::IsNullOrEmpty($first.Result)) {
        if ($process.HasExited) { Write-Host $process.StandardError.ReadToEnd() }
        throw "The Windows daemon did not report a listening port."
    }
    $ready = $first.Result | ConvertFrom-Json
    if ($ready.event -ne "ready" -or $ready.host -ne "127.0.0.1" -or -not $ready.port) {
        throw "The Windows daemon returned unexpected readiness data."
    }
    return $ready
}

$primary = $null
$secondary = $null
try {
    $primary = Start-StandaloneDaemon
    $ready = Read-Ready $primary
    $base = "http://127.0.0.1:$($ready.port)"
    $health = Invoke-RestMethod "$base/health" -TimeoutSec 10
    if (-not $health.ok -or $health.databasePath -ne (Join-Path $root "test.db")) {
        throw "The Windows daemon is not using its isolated database."
    }
    $new = Invoke-RestMethod "$base/projects" -Method Post -ContentType "application/json" -Body (@{path=$project} | ConvertTo-Json) -TimeoutSec 10
    $preview = Invoke-RestMethod "$base/projects/$($new.id)/files/content?path=hello.txt" -TimeoutSec 10
    if ($preview.content -ne "native smoke test") { throw "Windows file preview did not return the expected file." }
    foreach ($relative in @("..%2Foutside.txt", "escape%2Foutside.txt")) {
        try {
            Invoke-RestMethod "$base/projects/$($new.id)/files/content?path=$relative" -TimeoutSec 10 | Out-Null
            throw "An out-of-project file was returned."
        } catch [System.Net.WebException] {
            if ([int]$_.Exception.Response.StatusCode -notin @(400, 403)) { throw }
        }
    }
    $secondary = Start-StandaloneDaemon
    $attached = Read-Ready $secondary
    if ($attached.pid -ne $ready.pid -or $attached.port -ne $ready.port) {
        throw "A second client started another database owner."
    }
    $primary.StandardInput.Close()
    if (-not (Invoke-RestMethod "$base/health" -TimeoutSec 10).ok) { throw "One client closed the shared daemon." }
    $secondary.StandardInput.Close()
    $secondaryExited = $secondary.WaitForExit(20000)
    $primaryExited = $primary.WaitForExit(20000)
    $primaryStatus = if ($primaryExited) { $primary.ExitCode } else { "running" }
    $secondaryStatus = if ($secondaryExited) { $secondary.ExitCode } else { "running" }
    $endpointExists = (Test-Path (Join-Path $root "daemon-endpoint.json")) -or (Test-Path (Join-Path $root "daemon-control.json"))
    if ($primaryStatus -ne 0 -or $secondaryStatus -ne 0 -or $endpointExists) {
        if ($primaryExited) { Write-Host $primary.StandardError.ReadToEnd() }
        if ($secondaryExited) { Write-Host $secondary.StandardError.ReadToEnd() }
        throw "Windows daemon shutdown failed: owner=$primaryStatus attached=$secondaryStatus endpoint=$endpointExists"
    }
    Write-Host "Windows-only daemon verified: health, project file preview and scope, shared owner, clean shutdown."
} finally {
    foreach ($process in @($secondary, $primary)) {
        if ($null -ne $process -and -not $process.HasExited) { $process.StandardInput.Close() }
    }
}
