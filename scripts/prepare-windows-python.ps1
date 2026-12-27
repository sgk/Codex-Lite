param([Parameter(Mandatory)][string]$BuildDirectory)

$ErrorActionPreference = "Stop"
$version = "3.14.4"
if ($env:PROCESSOR_ARCHITECTURE -ne "AMD64") {
    throw "The bundled native trial currently targets Windows x64."
}
$package = Join-Path ([IO.Path]::GetTempPath()) ("CodexLitePython-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $package | Out-Null
$zip = Join-Path $package "python.zip"
# The official NuGet package is a private distribution; no machine-wide Python installation.
Invoke-WebRequest -UseBasicParsing -Uri "https://api.nuget.org/v3-flatcontainer/python/$version/python.$version.nupkg" -OutFile $zip
Expand-Archive -LiteralPath $zip -DestinationPath $package
$runtime = Join-Path $BuildDirectory "windows-python"
Copy-Item -LiteralPath (Join-Path $package "tools") -Destination $runtime -Recurse
$python = Join-Path $runtime "python.exe"
$daemon = Join-Path $BuildDirectory "daemon"
& $python -I -m pip install --disable-pip-version-check --no-input --target (Join-Path $runtime "Lib\site-packages") $daemon
if ($LASTEXITCODE -ne 0) {
    throw "Windows daemon dependencies could not be bundled."
}
& $python -I -c 'import codex_lite_daemon.main, httpx, starlette, uvicorn'
if ($LASTEXITCODE -ne 0) {
    throw "Bundled Windows daemon imports failed."
}
