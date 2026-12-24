"""The routes a host and a person call to see the API is there (R10).

`/health` is liveness: the process answers, with no database, so a database outage doesn't get
the process restarted. `/ready` is readiness: whether the database answers, so a host holds
traffic until it does, and says which failure it is (owner, 28 Nov 2026, Part E #81):
`db_unreachable` when the database refuses or can't be found (that answer comes at once),
`db_not_responding` when nothing comes back within READY_TIMEOUT_S: a frozen database, a
network that drops packets or a pool with no free connection sends no error of its own, so
only the limit tells "no answer" from "slow". Both are exempt from the flood limit.

When the AI service refused Holos's account (a bad key, no credit: R24 step 5.8), `/ready`
still answers 200, since the database and the crisis replies need no model, and says so in
`ai_service: "account_refused"`: a host that pulled every instance would take the helplines
down with them.
"""

import asyncio

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app import __version__
from app.config.limits import READY_TIMEOUT_S
from app.data.engine import get_async_engine
from app.orchestration.services import get_chat_breaker

router = APIRouter(tags=["health"])

NOT_RESPONDING = "The database didn't answer in time."
UNREACHABLE = "The database can't be reached."


@router.get("/")
async def root():
    return {"message": "Holos API", "version": __version__}


@router.get("/health")
async def health():
    return {"status": "healthy"}


@router.get("/ready")
async def ready(engine: AsyncEngine = Depends(get_async_engine),
                breaker=Depends(get_chat_breaker)):
    try:
        async with asyncio.timeout(READY_TIMEOUT_S), engine.connect() as conn:  # clock: readiness
            await conn.execute(text("SELECT 1"))
    except TimeoutError:
        return _not_ready("db_not_responding", NOT_RESPONDING)
    except Exception:  # refused, no such host, a rejected login: an answer, and a no
        return _not_ready("db_unreachable", UNREACHABLE)
    if breaker.account and breaker.state != "closed":
        return {"status": "ready", "ai_service": "account_refused"}
    return {"status": "ready"}


def _not_ready(code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=503, content={"code": code, "message": message})
