# watchdog.ps1 — keep the local relay services alive:
#   * TransMyModels (tmm)  on 127.0.0.1:8788
#   * new-api relay         on 127.0.0.1:3000
#
# The watchdog probes each health endpoint on a loop. A service is only
# restarted after two consecutive failed probes (to avoid flapping on a
# slow-but-healthy reply), and a fresh process gets a startup grace window
# before its failures count. Stale listeners on the target port are cleared
# and polled to release before a restart, so a hung process cannot hold the
# port. tmm stderr is appended to a log file so a boot crash survives the
# console closing; stdout stays on the visible console for the usage block.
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

$LogDir        = Join-Path $PSScriptRoot 'logs'
$IntervalSec   = 30
$FailThreshold = 2            # consecutive failures before restart
$ProbeTimeoutSec = 5
$GraceSec      = 15           # ignore unhealthy probes for a fresh process
$PortWaitSec   = 6            # poll until a killed listener releases the port

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$LogFile     = Join-Path $LogDir 'watchdog.log'
$TmmStderr   = Join-Path $LogDir 'tmm-stderr.log'
$TmmStdout   = Join-Path $LogDir 'tmm-stdout.log'
$NewApiStderr = Join-Path $LogDir 'newapi-stderr.log'
$NewApiStdout = Join-Path $LogDir 'newapi-stdout.log'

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

function Wait-PortFree([int]$port) {
    $deadline = (Get-Date).AddSeconds($PortWaitSec)
    while ((Get-Date) -lt $deadline) {
        $still = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
        if (-not $still) { return }
        Start-Sleep -Milliseconds 500
    }
    Write-Log "port :$port still held after ${PortWaitSec}s; proceeding anyway"
}

function Start-Tmm {
    # Visible console: stdout stays on screen for the usage/color block.
    # stderr is appended to tmm-stderr.log so a boot traceback survives the
    # console closing.
    $arg = "/k `"`"$PythonExe`" -m transmymodels serve 2>> `"$TmmStderr`"`""
    Start-Process -FilePath 'cmd.exe' -ArgumentList $arg -WorkingDirectory $TmmRepoDir
    Write-Log "started tmm in visible console (python -m transmymodels serve, stderr -> tmm-stderr.log)"
}

function Start-NewApi {
    Start-Process -FilePath $NewApiExe -WorkingDirectory $NewApiDir -WindowStyle Hidden `
        -RedirectStandardOutput $NewApiStdout -RedirectStandardError $NewApiStderr
    Write-Log "started new-api (hidden, stdout/stderr -> newapi-*.log)"
}

trap {
    Write-Log "watchdog trapped fatal: $($_.Exception.Message)"
    break
}

Write-Log "watchdog up (interval ${IntervalSec}s, fail threshold ${FailThreshold}, grace ${GraceSec}s)"

$tmmFails = 0
$newApiFails = 0
$tmmGraceUntil = [DateTime]::MinValue
$newApiGraceUntil = [DateTime]::MinValue

try {
    while ($true) {
        if (Test-Health $TmmHealth) {
            $tmmFails = 0
        } elseif ((Get-Date) -lt $tmmGraceUntil) {
            Write-Log "tmm in startup grace window, ignoring unhealthy probe"
        } else {
            $tmmFails++
            Write-Log "tmm unhealthy (consecutive fails: $tmmFails/$FailThreshold)"
            if ($tmmFails -ge $FailThreshold) {
                Write-Log "tmm restarting: clearing stale listener on :$TmmPort"
                Stop-PortListener $TmmPort
                Wait-PortFree $TmmPort
                Start-Tmm
                $tmmGraceUntil = (Get-Date).AddSeconds($GraceSec)
                $tmmFails = 0
            }
        }

        if (Test-Health $NewApiHealth) {
            $newApiFails = 0
        } elseif ((Get-Date) -lt $newApiGraceUntil) {
            Write-Log "new-api in startup grace window, ignoring unhealthy probe"
        } else {
            $newApiFails++
            Write-Log "new-api unhealthy (consecutive fails: $newApiFails/$FailThreshold)"
            if ($newApiFails -ge $FailThreshold) {
                Write-Log "new-api restarting: clearing stale listener on :$NewApiPort"
                Stop-PortListener $NewApiPort
                Wait-PortFree $NewApiPort
                Start-NewApi
                $newApiGraceUntil = (Get-Date).AddSeconds($GraceSec)
                $newApiFails = 0
            }
        }

        Start-Sleep -Seconds $IntervalSec
    }
} finally {
    Write-Log "watchdog exiting"
}
