"""verify-holos's backend: an empty holos_verify_e2e database, two invites, then the API.

    cd backend && PYTHONPATH=. conda run --no-capture-output -n holos python \
        ../.claude/skills/verify-holos/scripts/serve.py --mode real --port 8200 \
        --app-origin http://localhost:3200 --invites FILE

Reuses the browser tests' reset and invites (tests/e2e/server.py) on a database of its own, so a
verification run never empties holos_e2e, holos_test or the dev database. --mode real reads
backend/.env for the model and search keys (paid calls) and asks the model account first, so a
bad key or no credit fails the start; --mode fake runs the scripted models with no key in the
process, as the browser tests do. Logs at info: "Uvicorn running on", logged once the port is
bound, is the line holos-verify.mjs waits for.
"""

import argparse
import asyncio
import json
import math
import os
import shutil
import sys
from functools import lru_cache
from pathlib import Path

from sqlalchemy import make_url

from tests.e2e import server as e2e

DATABASE = "holos_verify_e2e"  # ends in _e2e, like the one name the browser tests' guard allows
# Photos of its own in both modes: its user ids start at 1 again on every fresh database, so in
# backend/uploads (real) or uploads-e2e (the browser tests) deleting its user 1 would delete theirs
PHOTOS = Path(__file__).resolve().parents[4] / "backend" / "uploads-verify"


async def check_account() -> None:
    """One minimal call on the app's own account check: refused, the start fails at once."""
    import httpx

    from app.config.settings import get_settings
    from app.config.speeds import ROUTER
    from app.orchestration.services import ROUTER_OPTIONS
    from app.providers import Breakers, CallPlan, ResilientProvider, Route
    from app.providers.openai import OpenAIProvider

    key = get_settings().openai_api_key
    assert key is not None  # load_settings requires it outside fake mode
    async with httpx.AsyncClient(timeout=None) as client:
        llm = ResilientProvider(Route(OpenAIProvider(key, http_client=client), ROUTER_OPTIONS),
                                None, Breakers())
        # No deadline of its own: a silent provider is ended by the app's header wait
        await llm.check_account(CallPlan(deadline=math.inf, speed=ROUTER, principal="verify"))


def main() -> None:
    parser = argparse.ArgumentParser(prog="serve.py")
    parser.add_argument("--mode", choices=("real", "fake"), required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--app-origin", required=True)
    parser.add_argument("--invites", required=True)
    parser.add_argument("--clean", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if not args.clean:
        url = make_url(e2e.database_url()).set(database=DATABASE).render_as_string(
            hide_password=False)
        api = f"http://localhost:{args.port}"
        if args.mode == "fake":
            env = e2e.environment(url, args.app_origin, api)
        else:
            # These win over backend/.env: load_dotenv never overrides a set variable
            env = dict(os.environ, LLM_MODE="real", ENVIRONMENT="development",
                       DATABASE_URL=url, APP_ORIGIN=args.app_origin, API_ORIGIN=api,
                       TRUSTED_PROXY="none",
                       # the frontend's .env.local holds Cloudflare's test site keys
                       TURNSTILE_SECRET_KEY=e2e.TURNSTILE_TEST_SECRET,
                       TURNSTILE_INTERACTIVE_SECRET_KEY=e2e.TURNSTILE_TEST_SECRET)
        env.update(PYTHONPATH=os.environ.get("PYTHONPATH", "."), PYTHONUNBUFFERED="1")
        os.execve(sys.executable, [sys.executable, __file__, *sys.argv[1:], "--clean"], env)

    from app.providers import ProviderError
    from app.storage import images

    # Before the rest of the app is imported, so every `from app.storage.images import` gets it
    images.get_image_store = lru_cache(maxsize=1)(lambda: images.LocalImageStore(PHOTOS))
    e2e.reset(os.environ["DATABASE_URL"])
    shutil.rmtree(PHOTOS, ignore_errors=True)  # last run's photos: their rows are gone
    if args.mode == "real":
        try:
            asyncio.run(check_account())
        except ProviderError as exc:
            sys.exit(f"verify-holos: the model account check failed ({type(exc).__name__}: "
                     f"{exc}). Check OPENAI_API_KEY and the account's credit.")
    made = asyncio.run(e2e.invites())
    with open(args.invites, "w") as out:
        out.write(json.dumps(made))
    os.chmod(args.invites, 0o600)

    import uvicorn

    uvicorn.run("app.main:app", port=args.port, log_level="info")


if __name__ == "__main__":
    main()
