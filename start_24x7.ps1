# DNSBP Terminal V4.2 — Pure Mid-Cap Solana Swing 24/7 Self-Healing Windows Watchdog Launcher
# Jalankan: powershell -ExecutionPolicy Bypass -File D:\dnsbp-terminal\start_24x7.ps1

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$ServerPy = Join-Path $Root "server.py"
$DataDir = Join-Path $Root "data"
$LogFile = Join-Path $DataDir "watchdog.log"
New-Item -ItemType Directory -Force -Path $DataDir | Out-Null

$PythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $PythonCmd) {
    Write-Host "[DNSBP V4.2 Watchdog] ERROR: 'python' tidak ditemukan di PATH!" -ForegroundColor Red
    exit 1
}

Write-Host "[DNSBP V4.2 Watchdog] Memulai Pure Mid-Cap Terminal di http://127.0.0.1:8787 (Tekan Ctrl+C untuk berhenti)..." -ForegroundColor Cyan

$Backoff = 5
while ($true) {
    # Rotate watchdog.log if > 5 MB to prevent unbounded 24/7 disk growth
    if ((Test-Path $LogFile) -and ((Get-Item $LogFile).Length -gt 5MB)) {
        $bak = "$LogFile.1"
        if (Test-Path $bak) { Remove-Item -Force $bak }
        Move-Item -Force $LogFile $bak
    }
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path $LogFile -Value "[$ts] Starting DNSBP Terminal V4.2 (Pure Mid-Cap)..."
    $startedAt = Get-Date
    $ErrorActionPreference = "Continue"
    $proc = Start-Process -FilePath $PythonCmd.Source -ArgumentList "`"$ServerPy`" --port 8787" -NoNewWindow -PassThru -Wait
    $code = $proc.ExitCode
    $uptimeSec = ((Get-Date) - $startedAt).TotalSeconds
    $ts2 = Get-Date -Format "yyyy-MM-dd HH:mm:ss"

    if ($code -eq 0) {
        Add-Content -Path $LogFile -Value "[$ts2] Server berhenti normal (exit 0). Watchdog selesai."
        Write-Host "[$ts2] Server berhenti normal (exit 0)." -ForegroundColor Green
        break
    }

    if ($uptimeSec -lt 15) {
        $Backoff = [Math]::Min(60, $Backoff * 2)
    } else {
        $Backoff = 5
    }
    Add-Content -Path $LogFile -Value "[$ts2] Server crash/berhenti (exit $code, uptime $([Math]::Round($uptimeSec,1))s). Restart dalam ${Backoff}s..."
    Write-Host "[$ts2] Server berhenti (exit $code). Memulai ulang otomatis dalam $Backoff detik..." -ForegroundColor Yellow
    Start-Sleep -Seconds $Backoff
}
