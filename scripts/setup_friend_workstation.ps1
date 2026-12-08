<#
.SYNOPSIS
    Prepares a Windows friend workstation to join the Tailscale mesh, accept OpenSSH test jobs, and serve T3 Code.

.DESCRIPTION
    1. Installs T3 Code (`t3`) cleanly in user-space via https://t3.codes/install.ps1 (with npm fallback).
    2. Installs Tailscale 1.106.4 from a local/USB MSI path or official download after SHA-256 verification.
    3. Authenticates Tailscale via optional -TailscaleAuthKey or standard interactive browser login (`tailscale up`).
    4. Installs -CoordinatorPublicKey into both ~/.ssh/authorized_keys and C:\ProgramData\ssh\administrators_authorized_keys
       (with strict OpenSSH icacls permissions) and enables OpenSSH Server (sshd) + firewall TCP 22 when Administrator.
    5. Clones or fast-forward pulls the mesh repository, detects Python + NVIDIA GPU, prints a copy-ready
       workstations.json block, and shows/optionally starts `t3 serve --tailscale-serve`.
#>
[CmdletBinding()]
param(
    [string]$TailscaleAuthKey = "",
    [string]$FriendName = "friend-workstation",
    [string]$CoordinatorPublicKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPgtj1QNmArDbZ8ImK/aj+1pbVVx3NLu1Q7BkiZ4aB0t coordinator-master",
    [string]$RepoUrl = "https://github.com/AmSach/ai-workstation-mesh.git",
    [string]$InstallDir = "$HOME\repos\ai-workstation-mesh",
    [string]$TailscaleMsiPath = "",
    [switch]$StartT3Serve,
    [switch]$StartBridgeWorker,
    [int]$BridgeIntervalSeconds = 60,
    [int]$TailscaleServePort = 443,
    [string]$TailscaleVersion = "1.106.4"
)

$ErrorActionPreference = "Stop"

function Test-IsAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Add-UniqueLineToFile {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string]$LineText
    )
    $parentDir = Split-Path -Parent $FilePath
    if (-not (Test-Path -LiteralPath $parentDir)) {
        New-Item -ItemType Directory -Force -Path $parentDir | Out-Null
    }
    $trimmed = $LineText.Trim()
    if (-not $trimmed) {
        return
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $rawLines = @()
    $hadBom = $false
    if (Test-Path -LiteralPath $FilePath) {
        $bytes = [System.IO.File]::ReadAllBytes($FilePath)
        $hadBom = ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF)
        $rawLines = @(Get-Content -LiteralPath $FilePath -ErrorAction SilentlyContinue | ForEach-Object {
            ($_ -replace "^\uFEFF", "").TrimEnd()
        } | Where-Object { $_ -ne "" })
    }
    if ($hadBom -or ($rawLines -notcontains $trimmed)) {
        $finalLines = if ($rawLines -notcontains $trimmed) { @($rawLines + $trimmed) } else { $rawLines }
        [System.IO.File]::WriteAllLines($FilePath, $finalLines, $utf8NoBom)
    }
}

function Install-CoordinatorSshKey {
    param(
        [string]$PublicKey,
        [bool]$IsAdmin
    )
    $cleanKey = ($PublicKey -replace "\r?\n", "").Trim()
    if (-not $cleanKey) {
        Write-Host "No -CoordinatorPublicKey provided; skipping authorized_keys installation." -ForegroundColor Yellow
        return
    }

    $userAuthKeys = Join-Path $HOME ".ssh\authorized_keys"
    Add-UniqueLineToFile -FilePath $userAuthKeys -LineText $cleanKey
    Write-Host "Installed coordinator public key into $userAuthKeys" -ForegroundColor Green

    if ($IsAdmin) {
        $adminAuthKeys = "C:\ProgramData\ssh\administrators_authorized_keys"
        Add-UniqueLineToFile -FilePath $adminAuthKeys -LineText $cleanKey
        & icacls.exe $adminAuthKeys /inheritance:r /grant "Administrators:F" /grant "SYSTEM:F" | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw "Failed setting strict OpenSSH ACLs on $adminAuthKeys (icacls exit $LASTEXITCODE)."
        }
        Write-Host "Installed coordinator public key with strict ACLs into $adminAuthKeys" -ForegroundColor Green
    }
}

function Get-DetectedRamGb {
    try {
        $pyCmd = Get-Command python -ErrorAction SilentlyContinue
        if ($pyCmd) {
            $pyCode = @"
import ctypes
class MemStat(ctypes.Structure):
    _fields_ = [
        ('dwLength', ctypes.c_ulong),
        ('dwMemoryLoad', ctypes.c_ulong),
        ('ullTotalPhys', ctypes.c_ulonglong),
        ('ullAvailPhys', ctypes.c_ulonglong),
        ('ullTotalPageFile', ctypes.c_ulonglong),
        ('ullAvailPageFile', ctypes.c_ulonglong),
        ('ullTotalVirtual', ctypes.c_ulonglong),
        ('ullAvailVirtual', ctypes.c_ulonglong),
        ('ullAvailExtendedVirtual', ctypes.c_ulonglong),
    ]
stat = MemStat()
stat.dwLength = ctypes.sizeof(MemStat)
ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
print(round(stat.ullTotalPhys / (1024 ** 3), 1))
"@
            $ramOut = $pyCode | & $pyCmd.Source - 2>$null
            if ($LASTEXITCODE -eq 0 -and $ramOut) {
                return [double]$ramOut.Trim()
            }
        }
    } catch {
        return 0.0
    }
    return 0.0
}

Write-Host "=== Step 1: Install T3 Code CLI (user-space) ===" -ForegroundColor Cyan
$localBin = Join-Path $HOME ".local\bin"
$t3Cmd = Join-Path $localBin "t3.cmd"
if (Get-Command t3 -ErrorAction SilentlyContinue) {
    Write-Host "t3 already available on PATH: $((Get-Command t3).Source)" -ForegroundColor Green
} elseif (Test-Path -LiteralPath $t3Cmd) {
    $env:PATH = "$env:PATH;$localBin"
    Write-Host "Found t3 shim at $t3Cmd" -ForegroundColor Green
} else {
    Write-Host "Running official installer https://t3.codes/install.ps1 ..."
    try {
        Invoke-RestMethod -Uri "https://t3.codes/install.ps1" | Invoke-Expression
    } catch {
        Write-Host "Direct PowerShell download failed ($($_.Exception.Message)); falling back to npm install -g t3@0.1.14 ..." -ForegroundColor Yellow
        npm.cmd install -g t3@0.1.14
    }
    if (($env:PATH -split ";") -notcontains $localBin) {
        $env:PATH = "$env:PATH;$localBin"
    }
}

$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (($userPath -split ";") -notcontains $localBin) {
    $cleanedUserPath = (($userPath -split ";" | Where-Object { $_.Trim() -ne "" }) + $localBin) -join ";"
    [Environment]::SetEnvironmentVariable("Path", $cleanedUserPath, "User")
}

$t3Exe = (Get-Command t3 -ErrorAction SilentlyContinue | Select-Object -First 1).Source
if (-not $t3Exe -and (Test-Path -LiteralPath $t3Cmd)) {
    $t3Exe = $t3Cmd
}
if ($t3Exe) {
    Write-Host "t3 version: $(& $t3Exe --version)" -ForegroundColor Green
}

Write-Host "=== Step 2: Install Tailscale $TailscaleVersion (SHA-256 verified) ===" -ForegroundColor Cyan
$tailscaleExe = "C:\Program Files\Tailscale\tailscale.exe"
if (-not (Test-Path -LiteralPath $tailscaleExe)) {
    $msiName = "tailscale-setup-$TailscaleVersion-amd64.msi"
    $baseUri = "https://pkgs.tailscale.com/stable"
    $localSiblingMsi = Join-Path $PSScriptRoot $msiName

    $resolvedMsi = ""
    $resolvedShaFile = ""
    if ($TailscaleMsiPath -and (Test-Path -LiteralPath $TailscaleMsiPath)) {
        $resolvedMsi = (Resolve-Path -LiteralPath $TailscaleMsiPath).Path
        if (Test-Path -LiteralPath "$resolvedMsi.sha256") {
            $resolvedShaFile = "$resolvedMsi.sha256"
        }
    } elseif (Test-Path -LiteralPath $localSiblingMsi) {
        $resolvedMsi = $localSiblingMsi
        if (Test-Path -LiteralPath "$localSiblingMsi.sha256") {
            $resolvedShaFile = "$localSiblingMsi.sha256"
        }
    }

    $tmpDir = Join-Path $env:TEMP "tailscale-setup"
    New-Item -ItemType Directory -Force -Path $tmpDir | Out-Null
    if (-not $resolvedMsi) {
        $resolvedMsi = Join-Path $tmpDir $msiName
        $resolvedShaFile = Join-Path $tmpDir "$msiName.sha256"
        Write-Host "Downloading official Tailscale MSI and SHA-256 from $baseUri ..."
        Invoke-WebRequest -Uri "$baseUri/$msiName.sha256" -OutFile $resolvedShaFile -UseBasicParsing
        Invoke-WebRequest -Uri "$baseUri/$msiName" -OutFile $resolvedMsi -UseBasicParsing
    } elseif (-not $resolvedShaFile) {
        $resolvedShaFile = Join-Path $tmpDir "$msiName.sha256"
        Invoke-WebRequest -Uri "$baseUri/$msiName.sha256" -OutFile $resolvedShaFile -UseBasicParsing
    }

    $expectedHash = ((Get-Content -LiteralPath $resolvedShaFile -Raw).Trim() -split "\s+")[0].ToLowerInvariant()
    $actualHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $resolvedMsi).Hash.ToLowerInvariant()
    if ($actualHash -ne $expectedHash) {
        throw "Tailscale MSI SHA-256 mismatch! Expected=$expectedHash Actual=$actualHash"
    }
    Write-Host "Verified Tailscale MSI SHA-256: $actualHash" -ForegroundColor Green

    $proc = Start-Process -FilePath "msiexec.exe" -ArgumentList @("/i", ('"{0}"' -f $resolvedMsi)) -Verb RunAs -Wait -PassThru
    if ($proc.ExitCode -ne 0) {
        throw "msiexec failed with exit code $($proc.ExitCode)"
    }
} else {
    Write-Host "Tailscale already installed at $tailscaleExe" -ForegroundColor Green
}

Write-Host "=== Step 3: Authenticate Tailscale ===" -ForegroundColor Cyan
if (Test-Path -LiteralPath $tailscaleExe) {
    if ($TailscaleAuthKey.Trim()) {
        Write-Host "Connecting Tailscale using provided auth key..." -ForegroundColor Cyan
        & $tailscaleExe up "--authkey=$($TailscaleAuthKey.Trim())"
    } else {
        $needLogin = $true
        try {
            $statusRaw = & $tailscaleExe status --json 2>$null
            if ($LASTEXITCODE -eq 0 -and $statusRaw) {
                $statusParsed = $statusRaw | ConvertFrom-Json
                if ($statusParsed.BackendState -eq "Running") {
                    $needLogin = $false
                    Write-Host "Tailscale is already authenticated and Running." -ForegroundColor Green
                }
            }
        } catch {
            $needLogin = $true
        }
        if ($needLogin) {
            Write-Host "Opening Tailscale browser authentication (`tailscale up`)..." -ForegroundColor Yellow
            & $tailscaleExe up
        }
    }
}

Write-Host "=== Step 4: Windows OpenSSH Server + Coordinator Public Key ===" -ForegroundColor Cyan
$isAdmin = Test-IsAdministrator
Install-CoordinatorSshKey -PublicKey $CoordinatorPublicKey -IsAdmin $isAdmin
if ($isAdmin) {
    $sshdSvc = Get-Service -Name sshd -ErrorAction SilentlyContinue
    if (-not $sshdSvc) {
        try {
            [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 -bor [Net.SecurityProtocolType]::Tls13
        } catch {
            [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        }
        try {
            $sshMsi = Join-Path $env:TEMP "OpenSSH-Win64-v10.4.0.0.msi"
            $sshMsiUrl = "https://github.com/PowerShell/Win32-OpenSSH/releases/download/10.4.0.0p1-Preview/OpenSSH-Win64-v10.4.0.0.msi"
            Write-Host "Installing official Microsoft Win32-OpenSSH Server MSI..." -ForegroundColor Cyan
            Invoke-WebRequest -Uri $sshMsiUrl -OutFile $sshMsi -UseBasicParsing
            $sshProc = Start-Process -FilePath "msiexec.exe" -ArgumentList @("/i", ('"{0}"' -f $sshMsi), "/qn", "ADDLOCAL=Server") -Wait -PassThru
            if ($sshProc.ExitCode -ne 0) {
                throw "OpenSSH MSI failed with exit code $($sshProc.ExitCode)."
            }
        } catch {
            Write-Host "Win32-OpenSSH MSI install failed ($($_.Exception.Message)); falling back to Add-WindowsCapability OpenSSH.Server..." -ForegroundColor Yellow
            $cap = Get-WindowsCapability -Online | Where-Object Name -like "OpenSSH.Server*" | Select-Object -First 1
            if ($cap -and $cap.State -ne "Installed") {
                Add-WindowsCapability -Online -Name $cap.Name | Out-Null
            }
        }
    }
    Start-Service sshd
    Set-Service -Name sshd -StartupType Automatic
    $existingFw = Get-NetFirewallRule -Name "OpenSSH-Server-In-TCP" -ErrorAction SilentlyContinue
    if ($existingFw) {
        Set-NetFirewallRule -Name "OpenSSH-Server-In-TCP" -Enabled True -Action Allow -Profile Any | Out-Null
    } else {
        New-NetFirewallRule -Name "OpenSSH-Server-In-TCP" -DisplayName "OpenSSH Server (sshd)" -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22 -Profile Any | Out-Null
    }
    Write-Host "OpenSSH Server (sshd) is running, set to Automatic, and firewall TCP 22 (Any profile) is allowed." -ForegroundColor Green
} else {
    Write-Host "Not running as Administrator: run PowerShell as Administrator to install OpenSSH Server and set administrators_authorized_keys ACLs:" -ForegroundColor Yellow
    Write-Host "  Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0; Start-Service sshd; Set-Service sshd -StartupType Automatic"
    Write-Host "  New-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -DisplayName 'OpenSSH Server (sshd)' -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22"
    if ($CoordinatorPublicKey.Trim()) {
        Write-Host "  Add-Content C:\ProgramData\ssh\administrators_authorized_keys '$($CoordinatorPublicKey.Trim())'; icacls C:\ProgramData\ssh\administrators_authorized_keys /inheritance:r /grant 'Administrators:F' /grant 'SYSTEM:F'"
    }
}

Write-Host "=== Step 5: Sync Mesh Repository ===" -ForegroundColor Cyan
$gitCmd = Get-Command git -ErrorAction SilentlyContinue
if ($gitCmd) {
    try {
        if (Test-Path -LiteralPath (Join-Path $InstallDir ".git")) {
            Write-Host "Pulling latest updates in $InstallDir ..."
            & $gitCmd.Source -C $InstallDir pull --ff-only
        } elseif (-not (Test-Path -LiteralPath $InstallDir)) {
            $repoParent = Split-Path -Parent $InstallDir
            if (-not (Test-Path -LiteralPath $repoParent)) {
                New-Item -ItemType Directory -Force -Path $repoParent | Out-Null
            }
            Write-Host "Cloning $RepoUrl into $InstallDir ..."
            & $gitCmd.Source clone $RepoUrl $InstallDir
        } else {
            Write-Host "$InstallDir already exists (non-git folder); leaving as-is." -ForegroundColor Yellow
        }
    } catch {
        Write-Host "Git sync warning: $($_.Exception.Message)" -ForegroundColor Yellow
    }
} else {
    Write-Host "Git not found on PATH; clone $RepoUrl manually into $InstallDir." -ForegroundColor Yellow
}

Write-Host "=== Step 6: Hardware Probe & Copy-Ready workstations.json Block ===" -ForegroundColor Cyan
$pythonCmd = Get-Command python -ErrorAction SilentlyContinue
$pythonPath = if ($pythonCmd) { $pythonCmd.Source } else { "python" }
$ramGb = Get-DetectedRamGb
$gpuName = ""
$vramGb = 0.0
$nvidiaSmi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
if ($nvidiaSmi) {
    try {
        $gpuLine = (& $nvidiaSmi.Source --query-gpu=name,memory.total --format=csv,noheader,nounits 2>$null | Select-Object -First 1)
        if ($gpuLine) {
            $parts = $gpuLine -split ","
            $gpuName = $parts[0].Trim()
            $vramGb = [Math]::Round(([double]$parts[1].Trim()) / 1024.0, 1)
        }
    } catch {
        $gpuName = ""
    }
}

$tailnetDns = "$FriendName.tailnet-pending.ts.net"
if (Test-Path -LiteralPath $tailscaleExe) {
    try {
        $tsJson = & $tailscaleExe status --json 2>$null | ConvertFrom-Json
        if ($tsJson.Self -and $tsJson.Self.DNSName) {
            $tailnetDns = $tsJson.Self.DNSName.TrimEnd(".")
        } elseif ($tsJson.Self -and $tsJson.Self.TailscaleIPs -and $tsJson.Self.TailscaleIPs.Count -gt 0) {
            $tailnetDns = $tsJson.Self.TailscaleIPs[0]
        }
    } catch {
        Write-Host "Could not read Tailscale DNSName yet." -ForegroundColor Yellow
    }
}

$tagsList = if ($gpuName) { @("windows", "gpu", "cuda", "fast") } else { @("windows", "cpu", "fast") }
$wsBlock = [ordered]@{
    name = $FriendName
    host = $tailnetDns
    ssh_user = $env:USERNAME
    ssh_port = 22
    os = "windows"
    python_exe = $pythonPath
    project_dir = $InstallDir
    tags = $tagsList
    min_ram_gb = $ramGb
    expected_vram_gb = $vramGb
    enabled = $true
}
if ($gpuName) {
    Write-Host "Detected GPU: $gpuName ($vramGb GiB VRAM), RAM: $ramGb GiB" -ForegroundColor Green
} else {
    Write-Host "Detected RAM: $ramGb GiB (no NVIDIA GPU reported by nvidia-smi)" -ForegroundColor Yellow
}
Write-Host "Copy-ready workstations.json entry:" -ForegroundColor Cyan
Write-Host ($wsBlock | ConvertTo-Json -Depth 4)

Write-Host "=== Step 7: Initialize Mailbox & Expose T3 Code Over Tailscale ===" -ForegroundColor Cyan
$bridgeScript = Join-Path $InstallDir "scripts\mesh_agent_bridge.py"
if ($pythonCmd -and (Test-Path -LiteralPath $bridgeScript)) {
    try {
        & $pythonCmd.Source $bridgeScript init-mailbox --workstation $FriendName | Out-Null
        Write-Host "Initialized mesh_mailbox for $FriendName." -ForegroundColor Green
        if ($StartBridgeWorker) {
            & $pythonCmd.Source $bridgeScript install-worker-autostart --workstation $FriendName --interval $BridgeIntervalSeconds --executor auto | Out-Null
            $workerLogDir = Join-Path $InstallDir "data"
            if (-not (Test-Path -LiteralPath $workerLogDir)) {
                New-Item -ItemType Directory -Force -Path $workerLogDir | Out-Null
            }
            $workerLog = Join-Path $workerLogDir "bridge_worker_$FriendName.log"
            Start-Process -FilePath $pythonCmd.Source -ArgumentList @($bridgeScript, "worker", "--workstation", $FriendName, "--interval", "$BridgeIntervalSeconds", "--executor", "auto") -WorkingDirectory $InstallDir -WindowStyle Hidden -RedirectStandardOutput $workerLog -RedirectStandardError "$workerLog.err"
            Write-Host "Registered autostart and launched 60s idle bridge worker for $FriendName." -ForegroundColor Green
        }
    } catch {
        Write-Host "Bridge initialization warning: $($_.Exception.Message)" -ForegroundColor Yellow
    }
}

Write-Host "Start T3 Code on this workstation over Tailscale Serve HTTPS:"
Write-Host "  t3 serve --tailscale-serve --tailscale-serve-port $TailscaleServePort --no-browser"
Write-Host "Mint a pairing link/QR code:"
Write-Host "  t3 pair --tailscale --tailscale-serve-port $TailscaleServePort"
Write-Host "Run 60s idle Markdown mailbox worker:"
Write-Host "  python scripts\mesh_agent_bridge.py worker --workstation $FriendName --interval $BridgeIntervalSeconds --executor auto"

if ($StartT3Serve -and $t3Exe) {
    Write-Host "Starting T3 Code with Tailscale Serve on HTTPS port $TailscaleServePort..." -ForegroundColor Green
    & $t3Exe serve --tailscale-serve --tailscale-serve-port $TailscaleServePort --no-browser
}
