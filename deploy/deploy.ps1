<#
Uploads the bot to your Oracle Cloud (or any Ubuntu) server and installs it as an always-on service.
Run it again any time to update the server with your latest code - the server's database is kept.

  powershell -ExecutionPolicy Bypass -File .\deploy\deploy.ps1 -Ip 1.2.3.4 -Key "C:\path\to\ssh-key.key"

Other actions:
  ... -Logs      show the bot's live log on the server (Ctrl+C to stop watching)
  ... -Restart   restart the bot on the server
#>
param(
    [Parameter(Mandatory = $true)] [string]$Ip,
    [Parameter(Mandatory = $true)] [string]$Key,
    [string]$User = "ubuntu",
    [switch]$Logs,
    [switch]$Restart,
    [switch]$DryRun
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Target = "$User@$Ip"

if (-not (Test-Path $Key)) { throw "SSH key not found: $Key" }
# Windows ssh refuses a private key that other accounts can read.
icacls $Key /inheritance:r /grant:r "$($env:USERNAME):R" | Out-Null
$SshOpts = @("-i", $Key, "-o", "StrictHostKeyChecking=accept-new", "-o", "ServerAliveInterval=30")

if ($Logs) { ssh @SshOpts -t $Target "sudo journalctl -u transaction-checker -f -n 100"; exit }
if ($Restart) { ssh @SshOpts $Target "sudo systemctl restart transaction-checker && sudo systemctl status transaction-checker --no-pager -n 10"; exit }

if (-not (Test-Path "$Root\.env")) { throw ".env is missing in $Root - the bot needs it (BOT_TOKEN, OWNER_IDS)." }

# Only one copy of the bot may run at a time, otherwise Telegram rejects one of them.
$local = Get-CimInstance Win32_Process -Filter "Name like 'python%'" | Where-Object { $_.CommandLine -match "main\.py" }
if ($local -and -not $DryRun) {
    Write-Host "Stopping the bot on this PC (only one copy may run at a time)..." -ForegroundColor Yellow
    $local | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 2
}

$Stage = Join-Path $env:TEMP "tc-upload"
if (Test-Path $Stage) { Remove-Item -Recurse -Force $Stage }
New-Item -ItemType Directory -Path $Stage | Out-Null

Write-Host "Packing the bot code..."
tar -czf "$Stage\app.tar.gz" -C $Root `
    --exclude "./.venv" --exclude "./data" --exclude "./backups" --exclude "./.git" `
    --exclude "./cloudflared.exe" --exclude "__pycache__" --exclude "*.pyc" --exclude "./deploy" .
if ($LASTEXITCODE -ne 0) { throw "Packing failed." }

if (Test-Path "$Root\data\payments.db") {
    Write-Host "Packing your database and photos (used only on the first install)..."
    tar -czf "$Stage\data.tar.gz" -C $Root data
    if ($LASTEXITCODE -ne 0) { throw "Packing the data folder failed." }
}

# The setup script must have Linux line endings or bash can't run it.
$sh = [IO.File]::ReadAllText("$PSScriptRoot\server_setup.sh") -replace "`r`n", "`n"
[IO.File]::WriteAllText("$Stage\server_setup.sh", $sh, (New-Object Text.UTF8Encoding($false)))

Get-ChildItem $Stage | ForEach-Object { "{0,-18} {1,8:N0} KB" -f $_.Name, ($_.Length / 1KB) }
if ($DryRun) { Write-Host "Dry run - nothing uploaded. Files are in $Stage"; exit }

Write-Host "Uploading to $Target ..."
ssh @SshOpts $Target "rm -rf /tmp/tc-upload && mkdir -p /tmp/tc-upload"
if ($LASTEXITCODE -ne 0) { throw "Can't connect to the server. Check the IP address and key file." }
scp @SshOpts "$Stage\app.tar.gz" "$Stage\server_setup.sh" "${Target}:/tmp/tc-upload/"
if (Test-Path "$Stage\data.tar.gz") { scp @SshOpts "$Stage\data.tar.gz" "${Target}:/tmp/tc-upload/" }
if ($LASTEXITCODE -ne 0) { throw "Upload failed." }

Write-Host "Installing on the server (10-15 minutes the first time, about 1 minute for updates)..."
ssh @SshOpts -t $Target "sudo bash /tmp/tc-upload/server_setup.sh /tmp/tc-upload"
if ($LASTEXITCODE -ne 0) { throw "Setup on the server failed - copy the text above and send it to Claude." }

Write-Host ""
Write-Host "The bot now runs on the server. Open it in Telegram and send /start." -ForegroundColor Green
Write-Host "Don't start it on this PC any more (start.bat) - only one copy may run."
