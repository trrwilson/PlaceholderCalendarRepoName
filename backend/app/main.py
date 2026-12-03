import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import router
from app.config import get_settings

# uvicorn's own logging config (see uvicorn.config.LOGGING_CONFIG) sets up the
# "uvicorn" / "uvicorn.access" loggers but never touches the root logger, so
# without this every app.* `logger.info(...)` call in the codebase (display
# probes, presence detection, …) is silently dropped — the console shows
# uvicorn's own request lines but none of the application's. `basicConfig` is
# a no-op if the root logger already has a handler, so this is safe regardless
# of import order relative to uvicorn's setup.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # The physical-display effector only reaches the OS when this process asserts
    # it owns the attached panel; probe once so diagnostics record the live
    # mechanism (docs/display-dimming-plan.md). On shutdown always hand the panel
    # back at full brightness — a dimming feature must never leave the wall dim.
    from app.display import get_display_store

    store = get_display_store()
    if get_settings().host_local_display:
        import asyncio

        await asyncio.to_thread(store.probe)

    # Presence: the aggregator itself is pure/free and built lazily on first
    # use. Bind the event loop unconditionally while presence is enabled — the
    # display-dim policy's on_signal hook needs it to bridge in from the
    # camera's background thread / a sync request handler thread, neither of
    # which run on it (see app/presence/display_policy.py). The camera thread
    # and the dim policy's countdown are each started only when their own gate
    # is also open (docs/camera-support-plan.md, docs/display-dimming-plan.md).
    if get_settings().presence_enabled:
        from app.presence import bind_event_loop, start_display_dim_policy

        bind_event_loop()
        start_display_dim_policy()
    if get_settings().host_local_camera:
        from app.presence import start_local_camera

        start_local_camera()

    # Eufy camera clip gallery: spawns the Node bridge child process and opens
    # its control socket. Feature-flagged (docs/eufy-sdk-integration.md); a
    # disabled install never imports app.eufy.service or touches Node.
    if get_settings().eufy_enabled:
        from app.eufy import start_eufy_service

        start_eufy_service()
    # Photo stream sync loop (docs/photo-stream-plan.md). Feature-flagged; a
    # disabled install never imports app.photos.service.
    if get_settings().photos_enabled:
        from app.photos import start_photo_service

        start_photo_service()
    # To Do tasks: feature-flagged background delta sync, isolated from the
    # calendar (docs/todo-integration-plan.md).
    if get_settings().todo_enabled:
        from app.todo import start_todo_service

        start_todo_service()
    # Exploratory XVF3800 direction telemetry for wake-candidate logging.
    if get_settings().wake_xvf_telemetry:
        from app.voice.xvf_telemetry import start_xvf_telemetry

        start_xvf_telemetry(get_settings().wake_xvf_beam_log_s)
    try:
        yield
    finally:
        await store.restore_full()
        if get_settings().host_local_camera:
            from app.presence import stop_local_camera

            stop_local_camera()
        if get_settings().presence_enabled:
            from app.presence import stop_display_dim_policy

            stop_display_dim_policy()
        if get_settings().eufy_enabled:
            from app.eufy import stop_eufy_service

            await stop_eufy_service()
        if get_settings().photos_enabled:
            from app.photos import stop_photo_service

            await stop_photo_service()
        if get_settings().todo_enabled:
            from app.todo import stop_todo_service

            await stop_todo_service()
        if get_settings().wake_xvf_telemetry:
            from app.voice.xvf_telemetry import stop_xvf_telemetry

            stop_xvf_telemetry()


app = FastAPI(title="Mission Control API", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        # the repo's .claude/launch.json dev port (Browser-pane preview)
        "http://localhost:5188",
        "http://127.0.0.1:5188",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(router)
