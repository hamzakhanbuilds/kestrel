# One-command install for Windows (Docker Desktop with the WSL 2 backend).  Run in PowerShell from the repository:
#   powershell -ExecutionPolicy Bypass -File deploy\install.ps1
# It never prints a secret and never puts one in an environment variable.
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

function Fail($message) { Write-Error $message; exit 1 }

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { Fail "Docker Desktop is not installed. Install it, start it, and run this again." }
docker compose version *> $null; if ($LASTEXITCODE -ne 0) { Fail "'docker compose' is not available. Update Docker Desktop." }
docker info *> $null; if ($LASTEXITCODE -ne 0) { Fail "Docker is installed but not running. Start Docker Desktop and try again." }

New-Item -ItemType Directory -Force -Path data, secrets | Out-Null
# make the folders private to your Windows user
foreach ($dir in @("data", "secrets")) { icacls $dir /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)F" | Out-Null }

if (-not (Test-Path config.yaml)) { Copy-Item config.docker.yaml config.yaml; Write-Host "Created config.yaml from config.docker.yaml." }
# The license is bound to this computer, and a container cannot see the host's identity: read it here and pass it in.
$machineId = (Get-ItemProperty -Path "HKLM:\SOFTWARE\Microsoft\Cryptography" -Name MachineGuid -ErrorAction SilentlyContinue).MachineGuid
if (-not (Test-Path .env)) { "BOT_IMAGE=trading-bot:1.0.0rc1`nBOT_UID=10001`nBOT_GID=10001`nBOT_MACHINE_ID=$machineId" | Set-Content -Path .env -Encoding ascii }

if (-not (Test-Path secrets\license.key)) {
    Write-Host ""
    $licensePath = Read-Host "Your license file (paste its path), or press Enter to continue in PAPER mode without one"
    if ($licensePath) {
        if (-not (Test-Path $licensePath)) { Fail "no such file: $licensePath" }
        Copy-Item $licensePath secrets\license.key
    }
}

Write-Host "`nBuilding the image (first time only; a few minutes)..."
docker compose build; if ($LASTEXITCODE -ne 0) { Fail "the build failed" }

Write-Host "`nSet-up: connect your broker, verify the account, choose a risk profile and strategies."
docker compose run --rm -v "${PWD}\config.yaml:/app/config.yaml:rw" -v "${PWD}\secrets:/run/secrets:rw" bot setup
if ($LASTEXITCODE -ne 0) { Fail "set-up did not finish; nothing was started" }

$user = Read-Host "`nDashboard user name (Enter to skip; run 'docker compose run --rm bot auth <name>' later)"
if ($user) { docker compose run --rm bot auth $user }

Write-Host "`nStarting the bot..."
docker compose up -d
Start-Sleep -Seconds 5
docker compose ps
Write-Host "`nDashboard:   https://127.0.0.1:8443  (a self-signed certificate: your browser will warn once)"
Write-Host "Status:      docker compose exec bot bot status"
Write-Host "Kill switch: docker compose exec bot bot freeze"
Write-Host "License:     docker compose run --rm bot fingerprint      (send the result to the seller)"
