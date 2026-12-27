param(
    [Parameter(Mandatory = $true)]
    [string]$BuildDirectory,
    [Parameter(Mandatory = $true)]
    [string]$DeploymentDirectory,
    [Parameter(Mandatory = $true)]
    [string]$DaemonEndpointPath,
    [string]$ProtectedProcessIds = "",
    [string]$LogPath = "",
    [switch]$NoLaunch
)

$ErrorActionPreference = "Stop"

if ($LogPath) {
    Start-Transcript -LiteralPath $LogPath -Force | Out-Null
}

function Assert-ExactChildPath {
    param(
        [string]$RuntimeDirectory,
        [string]$Candidate,
        [string]$ExpectedName
    )

    $expected = [System.IO.Path]::GetFullPath((Join-Path $RuntimeDirectory $ExpectedName))
    $resolved = [System.IO.Path]::GetFullPath($Candidate)
    if (-not [string]::Equals($resolved, $expected, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to replace unexpected runtime directory: $resolved"
    }
    return $resolved
}

function Assert-DeploymentFolder {
    param([string]$Path)

    if (-not (Test-Path -LiteralPath $Path)) { return }
    $item = Get-Item -LiteralPath $Path -Force
    # OneDrive folders also use ReparsePoint for cloud storage. Reject actual
    # directory links, not ordinary OneDrive deployment folders.
    if (-not $item.PSIsContainer -or -not [string]::IsNullOrWhiteSpace([string]$item.LinkType)) {
        throw "Refusing to rotate a file or linked deployment directory: $Path"
    }
    if (-not (Test-Path -LiteralPath (Join-Path $Path "CodexLite.dll") -PathType Leaf)) {
        throw "Refusing to rotate a directory without CodexLite.dll: $Path"
    }
}

function Activate-StagedDeployment {
    param([string]$RuntimeDirectory)

    $current = Assert-ExactChildPath $RuntimeDirectory (Join-Path $RuntimeDirectory "current") "current"
    $next = Assert-ExactChildPath $RuntimeDirectory (Join-Path $RuntimeDirectory "next") "next"
    $previous = Assert-ExactChildPath $RuntimeDirectory (Join-Path $RuntimeDirectory "previous") "previous"
    $previous2 = Assert-ExactChildPath $RuntimeDirectory (Join-Path $RuntimeDirectory "previous2") "previous2"
    $installed = Get-InstalledDeploymentDirectory $RuntimeDirectory
    $legacy = $installed -eq $RuntimeDirectory
    if (Test-Path -LiteralPath (Join-Path $RuntimeDirectory "swap")) {
        throw "A manual version switch is unfinished (swap exists): $RuntimeDirectory"
    }
    # Validate every existing target before moving or deleting anything. Never
    # prune by a wildcard or follow a user-created directory link.
    foreach ($directory in @($next, $current, $previous, $previous2)) {
        Assert-DeploymentFolder $directory
    }
    if (-not (Test-Path -LiteralPath (Join-Path $next "CodexLite.exe") -PathType Leaf) -or
        -not (Test-Path -LiteralPath (Join-Path $next "CodexLite.dll") -PathType Leaf)) {
        throw "Staged deployment is incomplete: $next"
    }
    if ($legacy -or (Test-Path -LiteralPath $current)) {
        if (Test-Path -LiteralPath $previous) {
            if (Test-Path -LiteralPath $previous2) {
                Remove-Item -LiteralPath $previous2 -Recurse -Force
                Write-Host "removed oldest deployment $previous2; keeping current and two previous generations"
            }
            Move-Item -LiteralPath $previous -Destination $previous2
        }
        if ($legacy) {
            # One-time migration from the old flat installation. Only runtime
            # payload moves; the container and its backup/staging folders stay.
            New-Item -ItemType Directory -Path $previous | Out-Null
            $payload = @(Get-ChildItem -LiteralPath $RuntimeDirectory -Force | Where-Object {
                $_.Name -notin @("current", "next", "previous", "previous2", "swap", "recovery.txt")
            })
            foreach ($item in $payload) {
                Copy-Item -LiteralPath $item.FullName -Destination $previous -Recurse -Force
            }
        }
        else {
            Move-Item -LiteralPath $current -Destination $previous
        }
    }
    # On a move failure, stop and leave the named backups for manual recovery;
    # do not silently launch a different version.
    Move-Item -LiteralPath $next -Destination $current
    if ($legacy) {
        # Keep the entire old flat runtime intact until the complete backup and
        # new current folder both exist. Remove only those copied payload items.
        foreach ($item in $payload) {
            Remove-Item -LiteralPath $item.FullName -Recurse -Force
        }
    }
    Write-Host "activated $current (previous deployments retained)"
}

function Get-InstalledDeploymentDirectory {
    param([string]$RuntimeDirectory)

    if (Test-Path -LiteralPath $RuntimeDirectory) {
        $rootItem = Get-Item -LiteralPath $RuntimeDirectory -Force
        if (-not $rootItem.PSIsContainer -or -not [string]::IsNullOrWhiteSpace([string]$rootItem.LinkType)) {
            throw "Installation root must be a real directory: $RuntimeDirectory"
        }
    }
    $current = Join-Path $RuntimeDirectory "current"
    $legacy = Test-Path -LiteralPath (Join-Path $RuntimeDirectory "CodexLite.dll") -PathType Leaf
    if ($legacy -and (Test-Path -LiteralPath $current)) {
        throw "Both flat and current deployments exist; resolve the unfinished migration: $RuntimeDirectory"
    }
    if ($legacy) {
        Assert-DeploymentFolder $RuntimeDirectory
        return $RuntimeDirectory
    }
    Assert-DeploymentFolder $current
    return $current
}

function Get-InstalledCodexLiteProcesses {
    param([string]$InstalledDirectory, [object[]]$Snapshot)
    $path = Join-Path $InstalledDirectory "CodexLite.exe"
    return @($Snapshot | Where-Object { $_.Name -eq "CodexLite.exe" -and $_.ExecutablePath -eq $path })
}

function Request-InstalledCodexLiteSelfStop {
    param([System.Diagnostics.Process]$Process, [string]$PipeName = "CodexLite-Deploy-Control")

    if (-not ("CodexLite.DeploymentPipe" -as [type])) {
        Write-Verbose "Loading the Windows deployment pipe identity API."
        Add-Type -Namespace CodexLite -Name DeploymentPipe -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("kernel32.dll", SetLastError = true)]
[return: System.Runtime.InteropServices.MarshalAs(System.Runtime.InteropServices.UnmanagedType.Bool)]
public static extern bool GetNamedPipeServerProcessId(Microsoft.Win32.SafeHandles.SafePipeHandle pipe, out uint processId);
'@
    }
    $pipe = [System.IO.Pipes.NamedPipeClientStream]::new(".", $PipeName, [System.IO.Pipes.PipeDirection]::Out, [System.IO.Pipes.PipeOptions]::Asynchronous)
    try {
        Write-Verbose "Connecting to the deployment pipe."
        $pipe.Connect(3000)
        Write-Verbose "Checking the deployment pipe process ID."
        [uint32]$serverProcessId = 0
        if (-not [CodexLite.DeploymentPipe]::GetNamedPipeServerProcessId($pipe.SafePipeHandle, [ref]$serverProcessId)) {
            $nativeError = [System.Runtime.InteropServices.Marshal]::GetLastWin32Error()
            throw "Could not verify the deployment pipe server PID (Win32 error $nativeError)."
        }
        if ($serverProcessId -ne $Process.Id -or $Process.HasExited) {
            throw "Deployment pipe belongs to PID $serverProcessId, not the live installed client PID $($Process.Id). No shutdown request was sent."
        }
        Write-Verbose "Deployment pipe verified for PID $serverProcessId."
        $commandBytes = [System.Text.Encoding]::UTF8.GetBytes("restart-for-deploy`n")
        $pipe.Write($commandBytes, 0, $commandBytes.Length)
        Write-Host "requested graceful self-stop for installed Codex Lite PID $($Process.Id)"
    }
    finally {
        $pipe.Dispose()
    }
}

function Stop-UnprotectedCodexLite {
    param([int[]]$ProtectedIds, [string]$InstalledDirectory)

    $protected = @{}
    foreach ($protectedId in $ProtectedIds) {
        $protected[$protectedId] = $true
    }
    $candidates = @(Get-InstalledCodexLiteProcesses $InstalledDirectory @(Get-CimInstance Win32_Process))
    foreach ($candidate in $candidates) {
        $candidatePid = [int]$candidate.ProcessId
        $process = Get-Process -Id $candidatePid -ErrorAction SilentlyContinue
        if ($null -eq $process) {
            continue
        }
        if ($process.Path -ne (Join-Path $InstalledDirectory "CodexLite.exe")) { continue }
        if ($protected.ContainsKey($candidatePid)) {
            Request-InstalledCodexLiteSelfStop -Process $process
            if (-not $process.WaitForExit(240000)) {
                throw "Installed Codex Lite PID $candidatePid did not exit after its graceful self-stop request."
            }
            continue
        }
        Write-Host "request graceful stop for Codex Lite PID $candidatePid"
        if (-not $process.CloseMainWindow()) {
            throw "Codex Lite PID $candidatePid did not accept a graceful stop request."
        }
        if (-not $process.WaitForExit(10000)) {
            throw "Codex Lite PID $candidatePid did not exit within 10 seconds."
        }
    }
}

function Get-CodexLiteWslChildren {
    param([string]$InstalledDirectory)
    # wslhost can retain the inherited Windows working directory after the
    # client window closes. Observe only this app's descendants, never stop
    # unrelated WSL sessions or restart the distribution.
    $snapshot = @(Get-CimInstance Win32_Process)
    $owners = @{}
    foreach ($item in (Get-InstalledCodexLiteProcesses $InstalledDirectory $snapshot)) {
        $owners[[int]$item.ProcessId] = $item.CreationDate
    }
    do {
        $changed = $false
        foreach ($item in $snapshot) {
            # ParentProcessId can refer to a newer, unrelated process after PID
            # reuse. A real descendant cannot predate its observed parent.
            if ($owners.ContainsKey([int]$item.ParentProcessId) -and
                $null -ne $item.CreationDate -and
                $null -ne $owners[[int]$item.ParentProcessId] -and
                $item.CreationDate -ge $owners[[int]$item.ParentProcessId] -and
                -not $owners.ContainsKey([int]$item.ProcessId)) {
                $owners[[int]$item.ProcessId] = $item.CreationDate
                $changed = $true
            }
        }
    } while ($changed)
    return @($snapshot | Where-Object {
        $owners.ContainsKey([int]$_.ProcessId) -and $_.Name -in @("wsl.exe", "wslhost.exe")
    })
}

function Wait-CodexLiteWslChildrenExit {
    param([object[]]$Children)

    $deadline = [DateTime]::UtcNow.AddSeconds(60)
    do {
        $remaining = @($Children | Where-Object {
            $observed = Get-CimInstance Win32_Process -Filter "ProcessId=$($_.ProcessId)"
            $null -ne $observed -and $observed.CreationDate -eq $_.CreationDate
        })
        if ($remaining.Count -eq 0) {
            Write-Host "Codex Lite WSL children exited; deployment directory is no longer their working directory"
            return
        }
        Start-Sleep -Milliseconds 250
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "Codex Lite WSL children still own the deployment directory after 60 seconds: $($remaining.ProcessId -join ',')"
}

function Wait-LocalDaemonExit {
    param([string]$EndpointPath)
    $deadline = [DateTime]::UtcNow.AddSeconds(30)
    do {
        if (-not (Test-Path -LiteralPath $EndpointPath -PathType Leaf)) { return }
        Start-Sleep -Milliseconds 250
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "The installed daemon still has a client lease. No shared daemon was stopped and current was not replaced."
}

if (-not (Test-Path -LiteralPath (Join-Path $BuildDirectory "CodexLite.dll") -PathType Leaf)) {
    throw "Build output is incomplete: $BuildDirectory"
}

$desktopDirectory = [System.IO.Path]::GetFullPath([Environment]::GetFolderPath("Desktop"))
# The independent helper must not retain the directory it is about to rename,
# even if its launcher inherited that native Windows working directory.
Write-Host "deployment helper native working directory: $([Environment]::CurrentDirectory)"
[Environment]::CurrentDirectory = $desktopDirectory
Set-Location -LiteralPath $desktopDirectory
$deploymentParent = [System.IO.Path]::GetFullPath((Split-Path -Parent $DeploymentDirectory))
if (-not [string]::Equals($deploymentParent, $desktopDirectory, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Refusing to deploy outside the Windows desktop: $DeploymentDirectory"
}
$installationDirectory = Assert-ExactChildPath -RuntimeDirectory $deploymentParent -Candidate $DeploymentDirectory -ExpectedName "Codex Lite"
$installedDirectory = Get-InstalledDeploymentDirectory $installationDirectory
New-Item -ItemType Directory -Path $installationDirectory -Force | Out-Null
$currentDirectory = Join-Path $installationDirectory "current"
$nextDirectory = Assert-ExactChildPath -RuntimeDirectory $installationDirectory -Candidate (Join-Path $installationDirectory "next") -ExpectedName "next"

if (Test-Path -LiteralPath $nextDirectory) {
    Assert-DeploymentFolder $nextDirectory
    Remove-Item -LiteralPath $nextDirectory -Recurse -Force
}
New-Item -ItemType Directory -Path $nextDirectory -Force | Out-Null
Copy-Item -Path (Join-Path $BuildDirectory "*") -Destination $nextDirectory -Recurse -Force
# Runtime configuration is administrator-owned, not an implicit build default.
# An explicitly packaged configuration replaces it; ordinary updates preserve it.
$installedCloudConfig = Join-Path $installedDirectory "cloud-sync.json"
$stagedCloudConfig = Join-Path $nextDirectory "cloud-sync.json"
if ((Test-Path -LiteralPath $installedCloudConfig -PathType Leaf) -and
    -not (Test-Path -LiteralPath $stagedCloudConfig -PathType Leaf)) {
    Copy-Item -LiteralPath $installedCloudConfig -Destination $stagedCloudConfig
    Write-Host "preserved installed cloud-sync.json"
}
foreach ($name in @("windows-runtime.json", "windows-only-runtime.json")) {
    $installedConfig = Join-Path $installedDirectory $name
    if ((Test-Path -LiteralPath $installedConfig -PathType Leaf) -and
        -not (Test-Path -LiteralPath (Join-Path $nextDirectory $name))) {
        Copy-Item -LiteralPath $installedConfig -Destination (Join-Path $nextDirectory $name)
        Write-Host "preserved installed $name"
    }
}
Write-Host "staged $BuildDirectory -> $nextDirectory"
$deploymentInfo = [ordered]@{
    preparedAtUtc = [DateTime]::UtcNow.ToString("o")
    clientVersion = [System.Diagnostics.FileVersionInfo]::GetVersionInfo((Join-Path $nextDirectory "CodexLite.dll")).FileVersion
    clientSha256 = (Get-FileHash -LiteralPath (Join-Path $nextDirectory "CodexLite.dll") -Algorithm SHA256).Hash
}
$deploymentInfo | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $nextDirectory "deployment-info.json") -Encoding UTF8
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "deployment-recovery.txt") -Destination (Join-Path $installationDirectory "recovery.txt") -Force

$protectedIds = @(
    $ProtectedProcessIds.Split(",", [System.StringSplitOptions]::RemoveEmptyEntries) |
        ForEach-Object { [int]$_ }
)
$wslChildren = @(Get-CodexLiteWslChildren -InstalledDirectory $installedDirectory)
Stop-UnprotectedCodexLite -ProtectedIds $protectedIds -InstalledDirectory $installedDirectory
Wait-LocalDaemonExit -EndpointPath $DaemonEndpointPath
Wait-CodexLiteWslChildrenExit -Children $wslChildren

Activate-StagedDeployment -RuntimeDirectory $installationDirectory

$executablePath = Join-Path $currentDirectory "CodexLite.exe"
$desktopDirectory = [Environment]::GetFolderPath("Desktop")
$shortcutPath = Join-Path $desktopDirectory "Codex Lite.lnk"
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = $executablePath
$shortcut.WorkingDirectory = $currentDirectory
$shortcut.IconLocation = "$executablePath,0"
$shortcut.Save()
Write-Host "updated desktop shortcut $shortcutPath"

if (-not $NoLaunch) {
    $launchedProcess = Start-Process -FilePath $executablePath -WorkingDirectory $currentDirectory -PassThru
    Start-Sleep -Milliseconds 500
    if ($launchedProcess.HasExited) {
        throw "The deployed Codex Lite process was not found after launch."
    }
    Write-Host "started deployed CodexLite.exe PID $($launchedProcess.Id)"
}

if ($LogPath) {
    Stop-Transcript | Out-Null
}
