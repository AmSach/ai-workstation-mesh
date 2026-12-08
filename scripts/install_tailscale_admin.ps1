<#
.SYNOPSIS
    Verifies the downloaded Tailscale Windows MSI SHA-256 checksum and launches an elevated UAC installer.

.DESCRIPTION
    Stays within standard Windows security boundaries: verifies SHA-256 integrity of the official
    Tailscale MSI in data\installers\, prompts the user explicitly via Windows UAC (`-Verb RunAs`),
    and prints the exact next login steps for connecting to the tailnet.
#>
[CmdletBinding()]
param(
    [switch]$Force,
    [switch]$RunLogin
)

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$installersDir = Join-Path $repoRoot "data\installers"
$msiPath = Join-Path $installersDir "tailscale-setup-1.106.4-amd64.msi"
$shaPath = Join-Path $installersDir "tailscale-setup-1.106.4-amd64.msi.sha256"
$tailscaleExe = "C:\Program Files\Tailscale\tailscale.exe"

if (-not (Test-Path -LiteralPath $msiPath)) {
    throw "Tailscale MSI not found at $msiPath."
}
if (-not (Test-Path -LiteralPath $shaPath)) {
    throw "Tailscale SHA256 file not found at $shaPath."
}

$expectedHash = ((Get-Content -LiteralPath $shaPath -Raw).Trim() -split "\s+")[0].ToLowerInvariant()
$actualHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $msiPath).Hash.ToLowerInvariant()

if ($actualHash -ne $expectedHash) {
    throw "SHA-256 mismatch for $msiPath. Expected: $expectedHash, Actual: $actualHash"
}
Write-Host "Verified Tailscale MSI SHA-256: $actualHash" -ForegroundColor Green

if ((Test-Path -LiteralPath $tailscaleExe) -and (-not $Force)) {
    Write-Host "Tailscale is already installed at $tailscaleExe. Pass -Force to re-run the MSI." -ForegroundColor Cyan
} else {
    Write-Host "Launching Windows MSI installer with standard UAC elevation prompt..." -ForegroundColor Yellow
    $msiArgs = @("/i", ('"{0}"' -f $msiPath))
    $process = Start-Process -FilePath "msiexec.exe" -ArgumentList $msiArgs -Verb RunAs -Wait -PassThru
    if ($process.ExitCode -ne 0) {
        throw "msiexec exited with code $($process.ExitCode)."
    }
    Write-Host "Tailscale MSI installation finished." -ForegroundColor Green
}

if (Test-Path -LiteralPath $tailscaleExe) {
    if ($RunLogin) {
        Write-Host "Starting Tailscale browser authentication (`tailscale up`)..." -ForegroundColor Cyan
        & $tailscaleExe up
    } else {
        Write-Host ""
        Write-Host "Next steps on this Windows workstation:" -ForegroundColor Cyan
        Write-Host "  1. Authenticate in your browser: & `"$tailscaleExe`" up"
        Write-Host "  2. Verify peers from repo root: python scripts\workstation_mesh.py peers"
        Write-Host "  Note: Windows uses OpenSSH Client/Server over Tailscale; Linux/macOS peers use `tailscale up --ssh`."
    }
}
