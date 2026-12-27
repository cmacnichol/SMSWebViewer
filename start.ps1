<#
.SYNOPSIS
    Startup script for SMS Web Viewer.
.DESCRIPTION
    Checks for the existence and validity of the .env file, Google OAuth credentials and
    the key that signs logins before launching the Docker container.
#>

$EnvFile = "$PSScriptRoot\.env"
$LogPrefix = "[SETUP]"

function Write-Log {
    param([string]$Message)
    $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Write-Host "$timestamp $LogPrefix $Message"
}

function New-SecretKey {
    $bytes = New-Object byte[] 32
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    -join ($bytes | ForEach-Object { $_.ToString("x2") })
}

Write-Log "Checking configuration..."

$needsCreation = $false
$needsUpdate = $false
$needsKey = $false

if (-not (Test-Path $EnvFile)) {
    Write-Log "The .env file is missing."
    $needsCreation = $true
} else {
    $content = Get-Content $EnvFile -Raw
    if ($content -notmatch "GCP_CLIENT_ID=.*[a-zA-Z0-9]") {
        Write-Log "GCP_CLIENT_ID is missing or malformed in the .env file."
        $needsUpdate = $true
    }
    if ($content -notmatch "GCP_CLIENT_SECRET=.*[a-zA-Z0-9]") {
        Write-Log "GCP_CLIENT_SECRET is missing or malformed in the .env file."
        $needsUpdate = $true
    }
    $loginIsOn = $content -notmatch "(?m)^\s*AUTH_MODE=[^\w\r\n]*NONE\b"
    if ($loginIsOn -and $content -notmatch "(?m)^\s*SECRET_KEY=.*[a-zA-Z0-9]") {
        Write-Log "SECRET_KEY, the key that signs logins, is missing in the .env file."
        $needsKey = $true
    }
}

if ($needsCreation) {
    Write-Log "Creating a new .env template file..."
    $Template = @"
# Private key that signs logins and encrypts the Google Drive connection, made for this install.
# If you change it, everyone has to log in again and reconnect Google Drive.
SECRET_KEY="$(New-SecretKey)"

# Google OAuth2 Credentials (REQUIRED)
GCP_CLIENT_ID=""
GCP_CLIENT_SECRET=""

# The redirect URI must match exactly what you put in Google Cloud Console
OAUTH_REDIRECT_URI="http://localhost:8000/api/auth/callback"

# Optional Sync settings
DEFAULT_COUNTRY_CODE="US"
# Time zone for sync schedules, such as "Europe/London"
TZ="UTC"
"@
    Set-Content -Path $EnvFile -Value $Template
    Write-Log "Created .env file at $EnvFile"
    Write-Host ""
    Write-Host "======================================================================" -ForegroundColor Yellow
    Write-Host " ACTION REQUIRED: Please edit the .env file and add your GCP" -ForegroundColor Yellow
    Write-Host " Client ID and Secret before continuing." -ForegroundColor Yellow
    Write-Host "======================================================================" -ForegroundColor Yellow
    exit 1
} elseif ($needsKey) {
    Write-Host ""
    Write-Host "======================================================================" -ForegroundColor Yellow
    Write-Host " ACTION REQUIRED: Login is on, and needs a signing key. Add this line" -ForegroundColor Yellow
    Write-Host " to $EnvFile and start this script again:" -ForegroundColor Yellow
    Write-Host " SECRET_KEY=$(New-SecretKey)" -ForegroundColor Yellow
    Write-Host ""
    Write-Host " If only you use the app, on this computer, you can turn login off" -ForegroundColor Yellow
    Write-Host " instead. See 'Running Without Login' in the README." -ForegroundColor Yellow
    Write-Host "======================================================================" -ForegroundColor Yellow
    exit 1
} elseif ($needsUpdate) {
    Write-Log "Your .env file exists but the Google OAuth credentials appear to be empty or malformed."
    Write-Host ""
    Write-Host "======================================================================" -ForegroundColor Yellow
    Write-Host " ACTION REQUIRED: Please open $EnvFile and ensure" -ForegroundColor Yellow
    Write-Host " GCP_CLIENT_ID and GCP_CLIENT_SECRET have valid values." -ForegroundColor Yellow
    Write-Host "======================================================================" -ForegroundColor Yellow
    exit 1
} else {
    Write-Log "Configuration looks good! GCP credentials found."
}

Write-Log "Starting SMS Web Viewer via Docker Compose..."
docker-compose up -d

if ($LASTEXITCODE -eq 0) {
    Write-Log "Application started successfully! Access it at http://localhost:8000"
    if ($loginIsOn) {
        Write-Log "New install? Log in as admin. This shows your first password: docker logs smsviewer"
    }
} else {
    Write-Log "Failed to start the application. Check docker-compose logs."
}
