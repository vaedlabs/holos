"""The chat stream (Plan C.2, C.5).

    POST /agents/chat/stream                                   → a new request's events
    GET  /agents/chat/stream/{client_request_id}?after=<seq>   → the rest of a request
    POST /agents/writes/{write_id}/confirm                     → log a pending write

POST runs stages 1–8: intake, the crisis check (before the session, so a crisis gets
helplines even without one), the session and CSRF check, the payload, admission and the
image. Then the request runs on its own (`orchestration.worker`): a dropped connection
doesn't stop it, and the phone reconnects with GET (Part E #34). A repeated
`client_request_id` attaches to the request it names instead of starting another.

GET is the reconnect: the events the phone missed after `seq` (or the `Last-Event-ID`
header), then the live ones, until the terminal event. It takes no lease, counts
nowhere and costs nothing.

Confirm (C.17, accounts): a write held after a web search or for a conflict with the
profile is gated again against the profile as it is now, then logged with its warnings,
in one transaction. The body may name what the person left out (`{"left_out":
["peanut"]}`, from the event's `attributes`) and the date, time and meal they confirm
(`at`, `meal`; else when they said it), and for a repeat, whether it replaces the entry
it repeats (`replace`, Part E #67). A held write waits with no time limit until it
is confirmed, discarded ("Don't log") or replaced by a newer one of its kind (Part E
#50). A repeat gets the first answer. Guests confirm in the browser, which keeps their
logs.
"""

import json
import logging
import uuid
from typing import Literal

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError

from app.agents.clock import known_zone, zone
from app.agents.schemas import CONTRACT_VERSION, ChatPayload, ConfirmWrite, StagedWrite, Usage
from app.config import limits
from app.config.settings import Settings, get_settings
from app.data.state_store import StateStore
from app.data.stream_store import StreamStore
from app.dependencies import (
    get_db_sessions,
    get_image_store,
    get_principal,
    get_state_store,
    get_stream_store,
)
from app.guardrails.crisis import CrisisMatch, crisis_check
from app.observability.background import Outcome, record
from app.observability.request_id import TRACE_ID
from app.observability.tracer import Trace
from app.orchestration import worker
from app.orchestration.admission import admit
from app.orchestration.composer import ERRORS, Composer, confirmation, trace_view
from app.orchestration.coordinator import ChatJob
from app.orchestration.principal import Principal, check_csrf, resolve_principal
from app.orchestration.services import Services, get_services
from app.orchestration.staging import (
    UNCHECKABLE,
    confirm_attributes,
    held_entry,
    logged_at_allowed,
    recheck,
    with_left_out,
)
from app.orchestration.stream import LiveSink, SavedSink, follow, sse_response
from app.providers import ImageInput
from app.routers.errors import ApiError
from app.routers.intake import clean_image, read_chat_request
from app.storage.context import Sessions, load_profile, save_crisis_turn, turn_saved
from app.storage.images import ImageStore
from app.storage.logs import delete_log, insert_log

log = logging.getLogger(__name__)
router = APIRouter(prefix="/agents/chat", tags=["chat"])
writes_router = APIRouter(prefix="/agents/writes", tags=["chat"])

NO_USAGE = Usage(tokens_in=0, tokens_out=0, cost_usd=0.0)


@router.post("/stream")
async def chat_stream(
    request: Request,
    store: StateStore = Depends(get_state_store),
    streams: StreamStore = Depends(get_stream_store),
    settings: Settings = Depends(get_settings),
    services: Services = Depends(get_services),
    sessions: Sessions = Depends(get_db_sessions),
    images: ImageStore = Depends(get_image_store),
) -> StreamingResponse:
    if worker.draining():
        raise ApiError(503, "server_busy", "Holos is restarting. Please try again in a few "
                       "seconds.", retry_after=5)
    intake = await read_chat_request(request)  # 2
    match = crisis_check(intake.message)  # 3
    if match.matched:
        return await _crisis_stream(request, store, settings, match, intake.payload, sessions)
    principal = await resolve_principal(request, store, settings)  # 4
    if principal is None:
        raise ApiError(401, "no_session", "Your session has ended. Please sign in again.")
    check_csrf(request, principal, settings)
    payload = _payload(intake.payload, principal)  # 5
    # Retry after a failure whose turn was saved after all (R23): that turn, nothing run
    if (payload.retry_of is not None and principal.user_id is not None
            and await turn_saved(sessions, principal.user_id, payload.retry_of)):
        raise ApiError(409, "saved", ERRORS["saved"])
    try:  # 6
        admitted = await admit(principal, payload.client_request_id, store,
                               settings.tavily_billing_day, breaker=services.breaker)
    except ApiError as refused:
        if refused.code == "duplicate_request":
            return await _attach(streams, principal, payload.client_request_id, refused)
        raise
    try:  # 7
        image = (ImageInput(await clean_image(intake.image), "image/jpeg")
                 if intake.image else None)
    except BaseException:
        await admitted.release()
        raise
    # 8: the stream opens; the request runs on its own from here
    trace_id = admitted.trace_id
    TRACE_ID.set(trace_id)  # this request's log lines name the trace too (R14)
    live = LiveSink()
    composer = Composer(trace_id, principal.mode, SavedSink(streams, trace_id, live))
    trace = Trace(trace_id, listener=composer.on_trace_step)
    job = ChatJob(principal=principal, payload=payload, admitted=admitted, composer=composer,
                  trace=trace, store=store, sessions=sessions, image=image, images=images)
    worker.spawn(worker.run_job(job, services, streams, payload.contract_version, live),
                 live, streams, trace_id)
    return sse_response(live.events())


@router.get("/stream/{client_request_id}")
async def reconnect(
    client_request_id: uuid.UUID,
    request: Request,
    after: int = Query(default=-1, ge=-1),
    principal: Principal = Depends(get_principal),
    streams: StreamStore = Depends(get_stream_store),
) -> StreamingResponse:
    last_seen = request.headers.get("last-event-id", "")
    if last_seen.isdigit():
        after = max(after, int(last_seen))
    state = await streams.find(principal.principal_key, client_request_id)
    if state is None:  # someone else's request looks like no request
        raise ApiError(404, "not_found", "There is no such request.")
    if state.finished and not await streams.after(state.trace_id, -1):
        raise ApiError(410, "expired", "This answer is no longer available. Please ask again.")
    return sse_response(follow(streams, state.trace_id, after))


@writes_router.post("/{write_id}/confirm")
async def confirm_write(
    write_id: uuid.UUID,
    body: ConfirmWrite | None = Body(default=None),
    principal: Principal = Depends(get_principal),
    store: StateStore = Depends(get_state_store),
    sessions: Sessions = Depends(get_db_sessions),
) -> JSONResponse:
    user_id = principal.user_id
    if user_id is None:  # a guest's pending entries live in the browser
        raise ApiError(404, "not_found", "There is no such entry to confirm.")
    body = body or ConfirmWrite()
    _check_zone(body.timezone)
    left_out = set(body.left_out)

    # Errors are raised inside the transaction: it rolls back and the write stays pending
    def confirmed(payload: dict) -> StagedWrite | None:
        write = held_entry(payload["kind"], payload)
        if write is None:
            return None
        if not left_out <= set(confirm_attributes(write)):
            raise ApiError(400, "bad_request", "Only what the warning names can be left out.")
        if body.meal is not None:
            if write.kind != "meal":
                raise ApiError(400, "bad_request", "Only a meal has a meal time.")
            write = write.model_copy(
                update={"args": write.args.model_copy(update={"meal": body.meal})})
        if body.at is not None and not logged_at_allowed(body.at):
            raise ApiError(400, "bad_date", "Choose a date and time in the last "
                           f"{limits.LOG_DATE_BACK.days} days, not in the future.")
        if body.replace and (write.repeat_of is None or write.repeat_of.log_id is None):
            raise ApiError(400, "bad_request", "This entry has no earlier one to replace.")
        return with_left_out(write, left_out)

    async def regate(payload: dict) -> str | None:
        write = confirmed(payload)
        if write is None:
            return UNCHECKABLE
        # Read under the row lock, so the check sees the profile as late as it can
        return recheck(write, (await load_profile(sessions, user_id)).profile)

    async def commit(session, payload: dict) -> dict:
        write = confirmed(payload)
        assert write is not None  # regate turned down one that doesn't read
        if body.replace and write.time_guessed:
            # Only guessed, and the repeat card has no time to pick: the earlier entry's
            # time stands (D064: a correction moved breakfast from 9:34 to 8:00, Part E #73)
            assert write.repeat_of is not None  # confirmed() checked it
            at = write.repeat_of.at
        else:
            at = body.at or write.at or payload["staged_at"]
        write = write.model_copy(update={"at": at, "time_guessed": False})
        if body.replace:  # gone already (deleted on the logs screen): logged all the same
            repeat = write.repeat_of
            assert repeat is not None and repeat.log_id is not None  # confirmed() checked
            await delete_log(session, user_id, write.kind, int(repeat.log_id))
        log_id = await insert_log(session, user_id, write, at=at)
        return {"writes": [confirmation(write, str(log_id), "account", at,
                                        zone(body.timezone))]}

    result = await store.confirm_write(write_id, user_id, regate, commit)
    return JSONResponse(result.body, status_code=result.status_code)


@writes_router.post("/{write_id}/discard")
async def discard_write(
    write_id: uuid.UUID,
    principal: Principal = Depends(get_principal),
    store: StateStore = Depends(get_state_store),
) -> JSONResponse:
    """"Don't log" (Part E #50): the entry is dropped, its content deleted."""
    if principal.user_id is None:
        raise ApiError(404, "not_found", "There is no such entry to confirm.")
    result = await store.discard_write(write_id, principal.user_id)
    return JSONResponse(result.body, status_code=result.status_code)


def _check_zone(name: str | None) -> None:
    if name is not None and not known_zone(name):
        raise ApiError(400, "bad_request", "Unknown time zone.")


def _payload(raw: dict, principal: Principal) -> ChatPayload:
    """C.2 stage 5: the payload, its contract version and the storage mode's rules."""
    version = raw.get("contract_version")
    if isinstance(version, int) and version < CONTRACT_VERSION - 1:
        raise ApiError(400, "upgrade_required", "Holos has been updated. Please reload.")
    try:
        payload = ChatPayload.model_validate(raw)
    except ValidationError:
        raise ApiError(400, "bad_request", "The message couldn't be read.") from None
    if payload.contract_version > CONTRACT_VERSION:
        raise ApiError(400, "bad_request", "Unknown contract version.")
    _check_zone(payload.timezone)
    if principal.user_id is not None:
        if (payload.guest_profile is not None or payload.guest_history is not None
                or payload.guest_logs is not None):
            raise ApiError(400, "bad_request", "An account's profile, history and logs are "
                           "kept by Holos, not sent with the message.")
    elif payload.guest_profile is not None:
        size = len(json.dumps(payload.guest_profile.model_dump(mode="json")).encode())
        if size > limits.GUEST_PROFILE_BYTES:
            raise ApiError(400, "bad_request", "The profile is too long.")
    return payload


async def _attach(streams: StreamStore, principal: Principal, client_request_id: uuid.UUID,
                  refused: ApiError) -> StreamingResponse:
    """A repeated `client_request_id`: the request it names, from the start (#34)."""
    state = await streams.find(principal.principal_key, client_request_id)
    if state is None:
        raise refused
    return sse_response(follow(streams, state.trace_id, -1))


async def _crisis_stream(request: Request, store: StateStore, settings: Settings,
                         match: CrisisMatch, payload: dict, sessions: Sessions
                         ) -> StreamingResponse:
    """Stage 3: the signed-off text and helplines, with no session needed and no LLM
    call. The flag is set only for a request that passes the session and CSRF check
    (C.16); a failed check never blocks the helplines. The stream isn't saved for
    reconnecting: it is complete at once. An account's turn is kept in its history, never
    for the models (E085): after the helplines are sent and before `done`, as every turn
    is saved before its `done` (C.5), so a reload after `done` shows it."""
    principal = await resolve_principal(request, store, settings)
    mode: Literal["guest", "account"] = principal.mode if principal is not None else "guest"
    checked = False
    if principal is not None:
        try:
            check_csrf(request, principal, settings)
        except ApiError:
            pass
        else:
            checked = True
            await store.set_crisis(principal.principal_key)
    trace_id = uuid.uuid4().hex
    trace = Trace(trace_id)
    trace.step("crisis", detail=match.rule_id or "")  # the rule, never the message
    live = LiveSink()
    composer = Composer(trace_id, mode, live)
    await composer.accepted(CONTRACT_VERSION)
    await composer.crisis()  # on its way now: nothing below holds the helplines back
    keep = principal.user_id if checked and principal is not None else None
    worker.spawn(_finish_crisis(composer, trace, sessions, payload, keep), live, None, trace_id)
    record(store.engine, Outcome(trace, principal.session.id_hash if principal else None,
                                 principal.user_id if principal else None, route="crisis",
                                 usage=NO_USAGE.model_dump(mode="json"), success=True))
    return sse_response(live.events())


async def _finish_crisis(composer: Composer, trace: Trace, sessions: Sessions, payload: dict,
                         user_id: int | None) -> None:
    """The account's turn kept, then `done`. A save that fails (the database's own limits
    end a stuck one, the watcher one on a lost database, R22) is logged and `done` goes
    anyway: the person already has the helplines. Found in P6.2's CI run: saved after the
    response instead, a reload right after `done` could read the history before the turn
    was in it."""
    try:
        if user_id is not None:
            await _keep_crisis_turn(sessions, user_id, payload, composer.trace_id,
                                    composer.shown)
    finally:  # the stream always ends: an open one would leave the chat waiting
        await composer.done(trace_view(trace, "crisis", [], [], [], NO_USAGE), NO_USAGE)


async def _keep_crisis_turn(sessions: Sessions, user_id: int, payload: dict, trace_id: str,
                            shown: list[dict]) -> None:
    """Only a request that validates is kept, as any other turn would be (E085)."""
    try:
        chat_payload = ChatPayload.model_validate(payload)
    except ValidationError:
        return
    try:
        await save_crisis_turn(sessions, user_id, chat_payload.client_request_id,
                               chat_payload.message, trace_id, shown)
    except Exception:
        log.exception("crisis turn not kept in the history: trace=%s", trace_id)
