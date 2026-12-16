# DNSBP Terminal V4.3.4 — Pure Mid-Cap Solana Swing 24/7 Self-Healing Windows Watchdog Launcher
# Jalankan: powershell -ExecutionPolicy Bypass -File D:\dnsbp-terminal\start_24x7.ps1

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$ServerPy = Join-Path $Root "server.py"
$DataDir = Join-Path $Root "data"
$LogFile = Join-Path $DataDir "watchdog.log"
$SrvOutLog = Join-Path $DataDir "server.stdout.log"
$SrvErrLog = Join-Path $DataDir "server.stderr.log"
$RunOutTmp = Join-Path $DataDir "server.stdout.run.tmp"
$RunErrTmp = Join-Path $DataDir "server.stderr.run.tmp"
New-Item -ItemType Directory -Force -Path $DataDir | Out-Null

$PythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $PythonCmd) {
    Write-Host "[DNSBP V4.3.4 Watchdog] ERROR: 'python' tidak ditemukan di PATH!" -ForegroundColor Red
    exit 1
}
$verOut = & $PythonCmd.Source --version 2>&1
if ($LASTEXITCODE -ne 0 -or ($verOut -notmatch "Python 3\.")) {
    Write-Host "[DNSBP V4.3.4 Watchdog] ERROR: Python 3 tidak valid ($verOut)." -ForegroundColor Red
    exit 1
}

function Rotate-LogIfLarge([string]$Path, [long]$MaxBytes = 5MB) {
    if ((Test-Path $Path) -and ((Get-Item $Path).Length -gt $MaxBytes)) {
        $bak = "$Path.1"
        if (Test-Path $bak) { Remove-Item -Force $bak }
        Move-Item -Force $Path $bak
    }
}

function Append-RunLog([string]$TmpPath, [string]$DestPath, [string]$Stamp) {
    if ((Test-Path $TmpPath) -and ((Get-Item $TmpPath).Length -gt 0)) {
        Add-Content -Path $DestPath -Value "=== RUN ENDED $Stamp ==="
        Get-Content -Raw -Path $TmpPath | Add-Content -Path $DestPath -NoNewline
        Add-Content -Path $DestPath -Value ""
    }
    if (Test-Path $TmpPath) { Remove-Item -Force -ErrorAction SilentlyContinue $TmpPath }
}

Write-Host "[DNSBP V4.3.4 Watchdog] Memulai Pure Mid-Cap Terminal di http://127.0.0.1:8787 (Tekan Ctrl+C untuk berhenti)..." -ForegroundColor Cyan

$Backoff = 5
while ($true) {
    $ErrorActionPreference = "Stop"
    Rotate-LogIfLarge $LogFile
    Rotate-LogIfLarge $SrvOutLog
    Rotate-LogIfLarge $SrvErrLog
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path $LogFile -Value "[$ts] Starting DNSBP Terminal V4.3.4 (Pure Mid-Cap)..."
    $startedAt = Get-Date

    $proc = $null
    try {
        $proc = Start-Process -FilePath $PythonCmd.Source `
            -ArgumentList "`"$ServerPy`" --host 127.0.0.1 --port 8787" `
            -NoNewWindow -PassThru -Wait `
            -RedirectStandardOutput $RunOutTmp `
            -RedirectStandardError $RunErrTmp
    } catch {
        $tsErr = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
        Add-Content -Path $LogFile -Value "[$tsErr] Start-Process error: $_"
        Write-Host "[$tsErr] Gagal menjalankan python: $_" -ForegroundColor Red
        Start-Sleep -Seconds $Backoff
        $Backoff = [Math]::Min(60, $Backoff * 2)
        continue
    } finally {
        $tsEnd = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
        Append-RunLog $RunOutTmp $SrvOutLog $tsEnd
        Append-RunLog $RunErrTmp $SrvErrLog $tsEnd
    }

    $code = if ($null -ne $proc) { $proc.ExitCode } else { -1 }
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
    Add-Content -Path $LogFile -Value "[$ts2] Server crash/berhenti (exit $code, uptime $([Math]::Round($uptimeSec,1))s). Traceback tersimpan di data\server.stderr.log. Restart dalam ${Backoff}s..."
    Write-Host "[$ts2] Server berhenti (exit $code). Memulai ulang otomatis dalam $Backoff detik..." -ForegroundColor Yellow
    Start-Sleep -Seconds $Backoff
}
