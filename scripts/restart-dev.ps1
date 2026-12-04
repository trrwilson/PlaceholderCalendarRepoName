# Redeploy Mission Control from THIS checkout: rebuild the frontend, then bounce
# the backend and the frontend server. This is the one command to run after
# pulling/merging a change. scripts/kiosk-start.ps1 (full device boot) calls it
# too and then opens the kiosk browser.
#
# The kiosk serves a static PRODUCTION build (vite build + vite preview), not the
# Vite dev server: React's development build records a performance entry per
# component render, which the browser never frees, and it ran the wall's tab out
# of memory after about a day. The open kiosk page notices the new build and
# reloads itself once the screen is idle (frontend/src/buildReload.ts), so a
# redeploy needs no browser restart.
#
# The new build goes to frontend/dist-next first and replaces frontend/dist only
# if it succeeds. A broken build leaves the running kiosk alone and exits non-zero.
#
# Every server starts with no window (conhost --headless), so nothing pops up in
# front of the kiosk. Logs: backend/uvicorn.out.log, frontend/preview.out.log, and
# this script's own frontend/deploy.log.
#
# Usage (from anywhere):
#   scripts\restart-dev.ps1                       # build + restart both
#   scripts\restart-dev.ps1 -SkipBuild            # restart only (Debug Restart uses this)
#   scripts\restart-dev.ps1 -Dev                  # Vite dev server with hot reload, for
#                                                 # active UI work; leaks memory if left running
#   scripts\restart-dev.ps1 -FrontendPort 5188    # a worktree's own port
#
# Each port is picked up from whatever is already listening, so it comes back on
# the same port. -BackendPort / -FrontendPort apply only when nothing was running.
# Only this checkout's frontend server is stopped, so it is safe to run alongside
# other worktrees' servers.

param(
    [int]$BackendPort = 8000,
    [int]$FrontendPort = 5173,
    [switch]$SkipBuild,
    [switch]$Dev
)

$ErrorActionPreference = 'Stop'
$repo      = Split-Path -Parent $PSScriptRoot
$backend   = Join-Path $repo 'backend'
$frontend  = Join-Path $repo 'frontend'
$dist      = Join-Path $frontend 'dist'
$distNext  = Join-Path $frontend 'dist-next'
$viteJs    = Join-Path $frontend 'node_modules\vite\bin\vite.js'

Start-Transcript -Path (Join-Path $frontend 'deploy.log') -Force | Out-Null
try {

function Write-Step($msg) { Write-Host "==> $msg" -ForegroundColor Cyan }

function Get-CommandLinePort {
    param([string]$CommandLine, [string]$Flag)
    if ($CommandLine -match [regex]::Escape($Flag) + '\s+(\d+)') { return [int]$Matches[1] }
    return $null
}

function Stop-ThisRepoProcess {
    param([string]$NameLike, [string]$CmdLike, [string]$What)
    $matched = @()
    Get-CimInstance Win32_Process -Filter "name='$NameLike'" |
        Where-Object { $_.CommandLine -and $_.CommandLine -like $CmdLike } |
        ForEach-Object {
            $matched += $_.CommandLine
            Write-Host "    stopping $What pid $($_.ProcessId)"
            try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop } catch { }
        }
    return $matched
}

function Wait-ForPortFree {
    param([int]$Port, [int]$TimeoutSec = 10)
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try { $busy = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop } catch { $busy = $null }
        if (-not $busy) { return }
        Start-Sleep -Milliseconds 300
    }
    Write-Warning "port $Port still busy after ${TimeoutSec}s — the fresh process may pick a different port"
}

function Wait-ForPortListening {
    param([int]$Port, [int]$TimeoutSec = 30)
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try { if (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop) { return $true } } catch { }
        Start-Sleep -Milliseconds 300
    }
    return $false
}

# Start a console program with no window at all. A plain Start-Process (even
# -WindowStyle Hidden) opens Windows Terminal in front of the kiosk when it is
# the default terminal; conhost --headless gives the process a console nobody sees.
function Start-Headless {
    param([string]$CommandLine, [string]$WorkingDirectory)
    Start-Process -FilePath 'conhost.exe' -ArgumentList "--headless $CommandLine" `
        -WorkingDirectory $WorkingDirectory -WindowStyle Hidden
}

# --- frontend build (before anything is stopped) ---------------------------------

if (-not $Dev -and -not $SkipBuild) {
    Write-Step "Building the frontend into dist-next"
    Push-Location $frontend
    try {
        $ErrorActionPreference = 'Continue'
        & npm run build -- --outDir dist-next --emptyOutDir 2>&1 | ForEach-Object { Write-Host $_ }
        $buildOk = $LASTEXITCODE -eq 0
        $ErrorActionPreference = 'Stop'
    } finally { Pop-Location }
    if (-not $buildOk) {
        Write-Error "Frontend build failed — the running kiosk was left untouched. See frontend/deploy.log."
    }
}
if (-not $Dev -and $SkipBuild -and -not (Test-Path (Join-Path $dist 'index.html'))) {
    Write-Error "No frontend/dist to serve — run without -SkipBuild first."
}

# --- backend -----------------------------------------------------------------

Write-Step "Stopping backend"
# Not directory-scoped like the frontend below: launching `python -m uvicorn` re-execs
# into a second interpreter (the venv shim, then the real Python312 process) and
# only the *first* hop's command line still carries this repo's path — the actual
# server-running process reports a bare `-m uvicorn app.main:app --port N` with no
# path at all. Killing only the first hop leaves the second one holding the port.
# In practice only one Mission Control backend runs at a time on a given machine,
# so the unscoped match is safe.
$backendCmds = Stop-ThisRepoProcess -NameLike 'python.exe' -CmdLike '*uvicorn*app.main*' -What 'backend'
foreach ($cmd in $backendCmds) { $found = Get-CommandLinePort -CommandLine $cmd -Flag '--port'; if ($found) { $BackendPort = $found } }
# The headless pwsh host that ran the previous backend's dev.ps1.
Stop-ThisRepoProcess -NameLike 'pwsh.exe' -CmdLike "*$backend\dev.ps1*" -What 'backend host' | Out-Null
Wait-ForPortFree -Port $BackendPort

Write-Step "Starting a fresh backend on port $BackendPort (backend/dev.ps1, log: backend/uvicorn.out.log)"
Start-Headless -CommandLine "pwsh.exe -NoLogo -NoProfile -File `"$(Join-Path $backend 'dev.ps1')`"" -WorkingDirectory $backend

# --- frontend ------------------------------------------------------------------

Write-Step "Stopping frontend"
# Scoped to this checkout's own frontend/node_modules — other worktrees run their
# own frontend servers on other ports and must not be touched by this script.
# (The repo path itself is inside `.../frontend/node_modules/vite/bin/vite.js`,
# i.e. it comes *before* the "vite" substring in the command line, not after — a
# `*vite*$frontend*` pattern silently matches nothing.)
$frontendCmds = Stop-ThisRepoProcess -NameLike 'node.exe' -CmdLike "*$frontend*vite*" -What 'vite'
foreach ($cmd in $frontendCmds) { $found = Get-CommandLinePort -CommandLine $cmd -Flag '--port'; if ($found) { $FrontendPort = $found } }
# Older launches went through an npm wrapper whose script path is global, so scope it
# by port instead; also the headless cmd host that held the log redirect.
Stop-ThisRepoProcess -NameLike 'node.exe' -CmdLike "*npm-cli.js*--port $FrontendPort*" -What 'npm wrapper' | Out-Null
Stop-ThisRepoProcess -NameLike 'cmd.exe' -CmdLike "*$frontend*vite*" -What 'frontend host' | Out-Null
Wait-ForPortFree -Port $FrontendPort

if (-not $Dev -and -not $SkipBuild) {
    # Swap only now that the old server is gone (it holds no lock on dist, but
    # serving a half-swapped folder would 404 lazily loaded chunks).
    if (Test-Path $dist) { Remove-Item -Recurse -Force $dist }
    Move-Item $distNext $dist
}

$mode = if ($Dev) { 'dev' } else { 'preview' }
$log = Join-Path $frontend 'preview.out.log'
Write-Step "Starting the frontend ($mode) on port $FrontendPort (log: frontend/preview.out.log)"
Start-Headless -CommandLine "cmd.exe /c `"node `"$viteJs`" $mode --port $FrontendPort --strictPort > `"$log`" 2>&1`"" -WorkingDirectory $frontend

if (Wait-ForPortListening -Port $FrontendPort) {
    Write-Host "    frontend listening on $FrontendPort" -ForegroundColor Green
} else {
    Write-Warning "frontend is not listening on $FrontendPort yet — see frontend/preview.out.log"
}

Write-Host ""
Write-Host "Redeployed. Backend: http://localhost:$BackendPort  Frontend: http://localhost:$FrontendPort" -ForegroundColor Green
if (-not $Dev) { Write-Host "An open kiosk page reloads itself onto the new build within ~2 minutes of idle." }

} finally {
    Stop-Transcript | Out-Null
}
