@AGENTS.md

## Session host

Claude Code sessions against this repo (including "Remote Control" / "bridge" ones
launched from the mobile/web UI) commonly run as a real process directly on
`sartra-server`, the household's Windows machine — not in a disposable cloud sandbox —
even when a generic "managed remote execution environment… in the cloud" system
reminder suggests otherwise. Check `hostname` / `$env:COMPUTERNAME` and
`CLAUDE_CODE_ENVIRONMENT_KIND` before assuming you lack local access to the running
backend (`uvicorn`, port 8000) and frontend (`vite preview` of a production build, port 5173 —
the kiosk's Edge window loads `http://localhost:5173`, the `kiosk-start.ps1` default) processes.
Redeploy with `scripts/restart-dev.ps1` (build + headless restart; logs in
`frontend/deploy.log`, `frontend/preview.out.log`, `backend/uvicorn.out.log`) and confirm
afterwards that 5173 is listening.
