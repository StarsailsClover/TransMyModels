# watchdog.ps1 — keep the local relay services alive:
#   * TransMyModels (tmm)  on 127.0.0.1:8788
#   * new-api relay         on 127.0.0.1:3000
#
# The watchdog probes each health endpoint on a loop. A service is only
# restarted after two consecutive failed probes (to avoid flapping on a
# slow-but-healthy reply). Stale listeners on the target port are cleared
# before a detached restart, so a hung process cannot hold the port.
#
# Registered as a Scheduled Task at logon (see run-hidden.vbs / task setup).

$ErrorActionPreference = 'SilentlyContinue'

# ---------- configuration ----------
$PythonExe    = 'C:\Users\Sails\AppData\Local\Programs\Python\Python314\python.exe'
$TmmRepoDir   = 'C:\Users\Sails\Doubao\chats\2026-10-30\new-chat\transmymodels'
$TmmHealth    = 'http://127.0.0.1:8788/health'
$TmmPort      = 8788

$NewApiDir    = 'C:\Users\Sails\Documents\Default Project'
$NewApiExe    = Join-Path $NewApiDir 'new-api-v1.0.0-rc.37.exe'
$NewApiHealth = 'http://127.0.0.1:3000/api/status'
$NewApiPort   = 3000

$LogDir       = Join-Path $PSScriptRoot 'logs'
$IntervalSec  = 30
$FailThreshold = 2            # consecutive failures before restart
$ProbeTimeoutSec = 5

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$LogFile = Join-Path $LogDir 'watchdog.log'

# ---------- single-instance guard ----------
$mutex = New-Object System.Threading.Mutex($false, 'Global\TransMyModelsRelayWatchdog')
if (-not $mutex.WaitOne(0)) { exit }

function Write-Log([string]$msg) {
    $line = "{0}  {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg
    Add-Content -LiteralPath $LogFile -Value $line -Encoding UTF8
    if ((Test-Path -LiteralPath $LogFile) -and (Get-Item -LiteralPath $LogFile).Length -gt 204800) {
        $tail = Get-Content -LiteralPath $LogFile -Tail 200
        Set-Content -LiteralPath $LogFile -Value $tail -Encoding UTF8
    }
}

function Test-Health([string]$url) {
    try {
        $r = Invoke-WebRequest -Uri $url -TimeoutSec $ProbeTimeoutSec -UseBasicParsing
        return $r.StatusCode -eq 200
    } catch {
        return $false
    }
}

function Stop-PortListener([int]$port) {
    $conns = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
    foreach ($c in $conns) {
        Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue
    }
}

function Start-Tmm {
    # Visible console so the usage/color block stays on screen; the watchdog
    # still (re)opens this window if tmm exits or stops answering health.
    Start-Process -FilePath 'cmd.exe' `
        -ArgumentList "/k `"`"$PythonExe`" -m transmymodels serve`"" `
        -WorkingDirectory $TmmRepoDir
    Write-Log "started tmm in visible console (python -m transmymodels serve)"
}

function Start-NewApi {
    Start-Process -FilePath $NewApiExe -WorkingDirectory $NewApiDir -WindowStyle Hidden
    Write-Log "started new-api"
}

Write-Log "watchdog up (interval ${IntervalSec}s, fail threshold ${FailThreshold})"

$tmmFails = 0
$newApiFails = 0

while ($true) {
    if (Test-Health $TmmHealth) {
        $tmmFails = 0
    } else {
        $tmmFails++
        Write-Log "tmm unhealthy (consecutive fails: $tmmFails/$FailThreshold)"
        if ($tmmFails -ge $FailThreshold) {
            Write-Log "tmm restarting: clearing stale listener on :$TmmPort"
            Stop-PortListener $TmmPort
            Start-Sleep -Seconds 1
            Start-Tmm
            $tmmFails = 0
        }
    }

    if (Test-Health $NewApiHealth) {
        $newApiFails = 0
    } else {
        $newApiFails++
        Write-Log "new-api unhealthy (consecutive fails: $newApiFails/$FailThreshold)"
        if ($newApiFails -ge $FailThreshold) {
            Write-Log "new-api restarting: clearing stale listener on :$NewApiPort"
            Stop-PortListener $NewApiPort
            Start-Sleep -Seconds 1
            Start-NewApi
            $newApiFails = 0
        }
    }

    Start-Sleep -Seconds $IntervalSec
}
