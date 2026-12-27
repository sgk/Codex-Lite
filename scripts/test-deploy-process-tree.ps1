$ErrorActionPreference = "Stop"
$VerbosePreference = "Continue"
$tokens = $null
$parseErrors = $null
$scriptPath = Join-Path $PSScriptRoot "deploy-debug.ps1"
$ast = [System.Management.Automation.Language.Parser]::ParseFile($scriptPath, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors.Count -gt 0) { throw "Deployment script has parse errors." }
foreach ($name in @("Get-InstalledCodexLiteProcesses", "Get-CodexLiteWslChildren", "Request-InstalledCodexLiteSelfStop")) {
    $functionAst = $ast.Find({ param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name
    }, $true)
    if ($null -eq $functionAst) { throw "Deployment process discovery function was not found: $name" }
    . ([scriptblock]::Create($functionAst.Extent.Text))
}

$now = [datetime]::UtcNow
$script:snapshot = @(
    [pscustomobject]@{ ProcessId = 10; ParentProcessId = 1; Name = "CodexLite.exe"; CreationDate = $now; ExecutablePath = "C:\Desktop\Codex Lite\current\CodexLite.exe" },
    [pscustomobject]@{ ProcessId = 11; ParentProcessId = 1; Name = "CodexLite.exe"; CreationDate = $now; ExecutablePath = "C:\Desktop\Codex Lite Native Trial\CodexLite.exe" },
    [pscustomobject]@{ ProcessId = 21; ParentProcessId = 11; Name = "wsl.exe"; CreationDate = $now.AddSeconds(1) },
    [pscustomobject]@{ ProcessId = 20; ParentProcessId = 10; Name = "wsl.exe"; CreationDate = $now.AddSeconds(1) },
    [pscustomobject]@{ ProcessId = 30; ParentProcessId = 20; Name = "wslhost.exe"; CreationDate = $now.AddSeconds(2) },
    # The old host's parent PID was reused by the new wsl.exe.
    [pscustomobject]@{ ProcessId = 40; ParentProcessId = 20; Name = "wslhost.exe"; CreationDate = $now.AddDays(-1) },
    [pscustomobject]@{ ProcessId = 50; ParentProcessId = 40; Name = "wsl.exe"; CreationDate = $now.AddSeconds(3) },
    [pscustomobject]@{ ProcessId = 60; ParentProcessId = 10; Name = "wslhost.exe"; CreationDate = $null }
)
function Get-CimInstance { param([string]$ClassName) return $script:snapshot }
$found = @(Get-CodexLiteWslChildren -InstalledDirectory "C:\Desktop\Codex Lite\current" | Sort-Object ProcessId | ForEach-Object { $_.ProcessId })
if (($found -join ",") -ne "20,30") {
    throw "Unexpected descendants: $($found -join ','). PID reuse or missing creation time must not establish ownership."
}
Write-Host "PASS: real WSL descendants included; reused parent PID and unknown creation time excluded."

function Test-DeployPipeIdentity {
    param([System.Diagnostics.Process]$ExpectedProcess, [bool]$ExpectCommand)
    $pipeName = "CodexLite-Deploy-Test-$([guid]::NewGuid())"
    $server = [System.IO.Pipes.NamedPipeServerStream]::new($pipeName, [System.IO.Pipes.PipeDirection]::In, 1, [System.IO.Pipes.PipeTransmissionMode]::Byte, [System.IO.Pipes.PipeOptions]::Asynchronous, 4096, 0)
    try {
        $connection = $server.WaitForConnectionAsync()
        $failure = $null
        try { Request-InstalledCodexLiteSelfStop -Process $ExpectedProcess -PipeName $pipeName }
        catch { $failure = $_ }
        if ($ExpectCommand -and $failure) { throw $failure }
        if (-not $connection.Wait(3000)) { throw "The test pipe did not connect: $failure" }
        $reader = [System.IO.StreamReader]::new($server)
        try {
            $read = $reader.ReadLineAsync()
            if (-not $read.Wait(3000)) { throw "The test pipe did not receive a command or disconnect: $failure" }
            $received = $read.Result
        }
        finally { $reader.Dispose() }
        if ($ExpectCommand) {
            if ($failure -or $received -ne "restart-for-deploy") { throw "Verified pipe did not receive restart: $failure" }
        }
        elseif ($null -ne $received -or $failure.Exception.Message -notlike "*No shutdown request was sent*") {
            throw "A pipe owned by another process must not receive any command."
        }
    }
    finally { $server.Dispose() }
}

Test-DeployPipeIdentity -ExpectedProcess (Get-Process -Id $PID) -ExpectCommand $true
Test-DeployPipeIdentity -ExpectedProcess (Get-Process -Id 4) -ExpectCommand $false
Write-Host "PASS: Windows pipe ownership verified before sending a shutdown request."
