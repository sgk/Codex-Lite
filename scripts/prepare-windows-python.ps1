param([Parameter(Mandatory)][string]$BuildDirectory)

$ErrorActionPreference = "Stop"
$version = "3.14.4"
if ($env:PROCESSOR_ARCHITECTURE -ne "AMD64") {
    throw "The bundled Windows runtime targets Windows x64."
}
$package = Join-Path ([IO.Path]::GetTempPath()) ("CodexLitePython-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $package | Out-Null
$zip = Join-Path $package "python.zip"
# The official NuGet package is a private distribution; no machine-wide Python installation.
Invoke-WebRequest -UseBasicParsing -Uri "https://api.nuget.org/v3-flatcontainer/python/$version/python.$version.nupkg" -OutFile $zip
Expand-Archive -LiteralPath $zip -DestinationPath $package
$runtime = Join-Path $package "tools"
$python = Join-Path $runtime "python.exe"
$daemon = Join-Path $package "daemon-source"
Copy-Item -LiteralPath (Join-Path $BuildDirectory "daemon") -Destination $daemon -Recurse
& $python -I -m pip install --disable-pip-version-check --no-input --target (Join-Path $runtime "Lib\site-packages") $daemon
if ($LASTEXITCODE -ne 0) {
    throw "Windows daemon dependencies could not be bundled."
}
& $python -I -c 'import codex_lite_daemon.main, httpx, starlette, uvicorn'
if ($LASTEXITCODE -ne 0) {
    throw "Bundled Windows daemon imports failed."
}
$destination = Join-Path $BuildDirectory "windows-python"
if (Test-Path -LiteralPath $destination) {
    $existing = Get-Item -LiteralPath $destination -Force
    if (-not $existing.PSIsContainer -or $existing.LinkType) { throw "Unexpected build runtime location: $destination" }
    Remove-Item -LiteralPath $destination -Recurse -Force
}
Copy-Item -LiteralPath $runtime -Destination $destination -Recurse
