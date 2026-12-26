# Install a separate, offline test copy. Never stops or starts either client.
$ErrorActionPreference = "Stop"
$desktop = [Environment]::GetFolderPath("DesktopDirectory")
if (-not $desktop -or -not (Test-Path -LiteralPath $desktop -PathType Container)) {
    throw "Windows desktop directory not found."
}
$destination = Join-Path $desktop "Codex Lite Native Trial"
if (Test-Path -LiteralPath $destination) {
    throw "The trial installation already exists: $destination"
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
New-Item -ItemType Directory -Path $destination | Out-Null
Get-ChildItem -LiteralPath $build | Where-Object {
    $_.Name -notin @("remote-agent", "cloud-sync.json", "cloud-sync.example.json", "remote-oauth.json", "remote-oauth.local.json")
} | ForEach-Object {
    Copy-Item -LiteralPath $_.FullName -Destination $destination -Recurse
}
New-Item -ItemType File -Path (Join-Path $destination "isolated-trial") | Out-Null
Write-Host "Installed: $(Join-Path $destination 'CodexLite.exe')"
