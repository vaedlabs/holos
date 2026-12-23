"""The Holos API: the FastAPI app, its middleware, its routes, and start-up and shutdown.

Run with uvicorn (docs/project/commands.md). Settings are read and checked before anything else
(`app/config/settings.py`), so a bad value stops the app here, not on a later request.
"""

import asyncio
import gc
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.config.settings import get_settings
from app.dependencies import get_state_store, get_stream_store
from app.guardrails.crisis import crisis_check
from app.guardrails.loader import get_guardrails
from app.guardrails.matcher import get_matcher
from app.middleware.error_handler import register_error_handlers
from app.middleware.flood import FloodLimit
from app.middleware.headers import SecurityHeaders
from app.observability.logs import setup_logging
from app.observability.request_id import RequestId
from app.orchestration.services import get_services
from app.routers import account, auth, chat, health, session
from app.routers.crud import conversation, logs, medical, preferences
from app.routers.errors import ApiError, api_error_handler

logger = logging.getLogger(__name__)


async def shutdown(app: FastAPI) -> None:
    """A planned restart takes no new chat requests and lets running ones end, then their
    traces are written (Plan C.5, Part E #34); uvicorn waits for this before the process
    exits. In this order: the jobs stop, the chat requests drain, the trace writes settle, and
    last the database watcher, which is what ends any of them on a lost database (R22)."""
    from app.data import liveness, watch
    from app.jobs import scheduler
    from app.observability import background
    from app.orchestration import worker

    if jobs := getattr(app.state, "jobs", None):
        await scheduler.stop(jobs)
        logger.info("shutdown: jobs stopped")
    await worker.drain()
    logger.info("shutdown: chat requests drained")
    await background.settled()
    logger.info("shutdown: trace writes settled")
    # Its lock's release tells other processes this one is gone, at once (R24)
    await liveness.get_liveness().close()
    await asyncio.to_thread(watch.stop)  # it may be mid-ask


def freeze_startup() -> int:
    """Load what the process keeps for its whole life, then leave it out of the garbage
    collector's full collections. A full collection stops every request on the loop for as
    long as it scans, and it scanned these objects, most of the heap, every time: 47-125 ms
    under load (P6.4, D096); frozen, under 5 ms. Returns how many objects were frozen."""
    for load in (get_settings, get_guardrails, get_matcher, get_services, get_state_store,
                 get_stream_store):
        load()
    crisis_check("")  # its phrases, compiled on the first message
    gc.collect()  # what is garbage now is freed, never frozen
    gc.freeze()
    return gc.get_freeze_count()


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.data.engine import get_async_engine
    from app.jobs import scheduler
    from app.storage.images import get_image_store

    settings = get_settings()
    setup_logging(settings)
    logger.info("web search is %s", "on" if settings.web_search_on else "off (no TAVILY_API_KEY)")
    # The 2-minute clean-up (Plan C.19): every process runs it, one at a time does the work
    app.state.jobs = scheduler.start(scheduler.Jobs(get_async_engine(), get_image_store()))
    logger.info("startup: %d objects left out of garbage collection", freeze_startup())
    yield
    await shutdown(app)


app = FastAPI(
    title="Holos API",
    description="AI-powered fitness application with specialized agents",
    version=__version__,
    lifespan=lifespan,
)

register_error_handlers(app)
# Starlette types a handler as taking any Exception; it calls this one only for ApiError
app.add_exception_handler(ApiError, api_error_handler)  # type: ignore[arg-type]  # see above

# Middleware: the last one added runs first. The request ID wraps everything, so every log
# line has it; security headers wrap the rest; CORS wraps the flood limit, so preflights never
# count and a 429 carries CORS headers.
app.add_middleware(FloodLimit, store=get_state_store, settings=get_settings)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[get_settings().app_origin],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-CSRF-Token", "X-Contract-Version"],
    # The browser may read the ID of a response it got, to keep it with an error (R14)
    expose_headers=["x-request-id"],
)
app.add_middleware(SecurityHeaders)
app.add_middleware(RequestId, settings=get_settings)


app.include_router(health.router)
app.include_router(auth.router)
app.include_router(auth.invites_router)
app.include_router(session.router)
app.include_router(medical.router)
app.include_router(chat.router)
app.include_router(chat.writes_router)
app.include_router(account.router)
app.include_router(preferences.router)
app.include_router(conversation.router)
app.include_router(logs.router)
