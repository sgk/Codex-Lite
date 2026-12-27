param(
    [Parameter(Mandatory)][string]$InstallationDirectory,
    [Parameter(Mandatory)][string]$Archive
)

$ErrorActionPreference = "Stop"
if (-not (Test-Path -LiteralPath (Join-Path $InstallationDirectory "windows-only") -PathType Leaf)) {
    throw "The source is not a Windows-only installation."
}
if (Test-Path -LiteralPath $Archive) { throw "Archive already exists: $Archive" }
$names = @("daemon", "windows-python", "windows-only", "isolated-trial", "windows-only-runtime.example.json",
           "CodexLite.deps.json", "CodexLite.runtimeconfig.json")
$payload = @(Get-ChildItem -LiteralPath $InstallationDirectory | Where-Object {
    $_.Name -in $names -or (-not $_.PSIsContainer -and ($_.Extension -eq ".dll" -or $_.Name -eq "CodexLite.exe"))
})
Compress-Archive -LiteralPath @($payload.FullName) -DestinationPath $Archive
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = [IO.Compression.ZipFile]::OpenRead($Archive)
try {
    $entries = @($zip.Entries | ForEach-Object { $_.FullName.Replace("\", "/") })
    foreach ($required in @("CodexLite.exe", "windows-only", "windows-python/python.exe", "daemon/codex_lite_daemon/main.py")) {
        if ($required -notin $entries) { throw "Archive is missing $required" }
    }
    if ($entries | Where-Object { $_ -match "(?:^|/)(windows-only-runtime\.json|windows-runtime\.json|cloud-sync\.json|auth\.json|daemon-control\.json)$" }) {
        throw "Archive contains local settings or state."
    }
    Write-Host "Verified portable Windows-only archive: $Archive"
} finally {
    $zip.Dispose()
}
