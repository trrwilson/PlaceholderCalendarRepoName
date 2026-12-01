# Bounce the Mission Control backend + frontend dev processes running from THIS
# checkout, after pulling/merging a change during agent-driven development — the
# same stop-then-start dance an agent session otherwise repeats by hand every time.
# Unlike scripts/kiosk-start.ps1 (full device boot: backend + frontend + a fresh
# kiosk browser window), this is the tighter dev-loop version: no browser is opened,
# and each process is only stopped if it's actually running from this repo's own
# backend/frontend directories, so it's safe to run alongside other worktrees'
# dev servers on the same machine.
#
# The microphone is the XVF3800 USB array, a plain OS audio device: there is no mic
# daemon or feeder to cycle around the restart.
#
# Usage (from anywhere):
#   C:\...\PlaceholderCalendarRepoName\scripts\restart-dev.ps1
#   C:\...\PlaceholderCalendarRepoName\scripts\restart-dev.ps1 -BackendPort 8000 -FrontendPort 5188
#
# Each port is auto-detected from whatever's currently listening (so it comes back
# up on the same port it was already using) and only falls back to the -BackendPort
# / -FrontendPort defaults when nothing was running yet.

param(
    [int]$BackendPort = 8000,
    [int]$FrontendPort = 5173
)

$ErrorActionPreference = 'Stop'
$repo      = Split-Path -Parent $PSScriptRoot
$backend   = Join-Path $repo 'backend'
$frontend  = Join-Path $repo 'frontend'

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

# --- backend -----------------------------------------------------------------

Write-Step "Stopping backend"
# Not directory-scoped like frontend below: launching `python -m uvicorn` re-execs
# into a second interpreter (the venv shim, then the real Python312 process) and
# only the *first* hop's command line still carries this repo's path — the actual
# server-running process reports a bare `-m uvicorn app.main:app --port N` with no
# path at all. Killing only the first hop leaves the second one holding the port.
# In practice only one Mission Control backend runs at a time on a given machine,
# so the unscoped match is safe.
$backendCmds = Stop-ThisRepoProcess -NameLike 'python.exe' -CmdLike '*uvicorn*app.main*' -What 'backend'
foreach ($cmd in $backendCmds) { $found = Get-CommandLinePort -CommandLine $cmd -Flag '--port'; if ($found) { $BackendPort = $found } }
Wait-ForPortFree -Port $BackendPort

Write-Step "Starting a fresh backend on port $BackendPort (backend/dev.ps1)"
Start-Process -FilePath 'pwsh.exe' `
    -ArgumentList '-NoLogo', '-NoProfile', '-NoExit', '-File', (Join-Path $backend 'dev.ps1') `
    -WorkingDirectory $backend

# --- frontend ------------------------------------------------------------------

Write-Step "Stopping frontend"
# Scoped to this checkout's own frontend/node_modules — other worktrees run their
# own Vite dev servers on other ports and must not be touched by this script.
# (The repo path itself is inside `.../frontend/node_modules/.bin/../vite/bin/vite.js`,
# i.e. it comes *before* the "vite" substring in the command line, not after — a
# `*vite*$frontend*` pattern silently matches nothing.)
$frontendCmds = Stop-ThisRepoProcess -NameLike 'node.exe' -CmdLike "*$frontend*vite*" -What 'vite'
foreach ($cmd in $frontendCmds) { $found = Get-CommandLinePort -CommandLine $cmd -Flag '--port'; if ($found) { $FrontendPort = $found } }
# The npm wrapper's own script path is global (Program Files, not this repo), so it
# can't be directory-scoped like Vite above — scope it by the port it was told to
# forward instead, so a sibling worktree's npm wrapper (a different port) is left alone.
Stop-ThisRepoProcess -NameLike 'node.exe' -CmdLike "*npm-cli.js*--port $FrontendPort*" -What 'npm wrapper' | Out-Null
Wait-ForPortFree -Port $FrontendPort

Write-Step "Starting a fresh frontend on port $FrontendPort"
Start-Process -FilePath 'cmd.exe' `
    -ArgumentList '/k', 'npm', 'run', 'dev', '--', '--port', $FrontendPort, '--strictPort' `
    -WorkingDirectory $frontend

Write-Host ""
Write-Host "Restarted. Backend: http://localhost:$BackendPort  Frontend: http://localhost:$FrontendPort" -ForegroundColor Green
