"""LLM_MODE=fake (P5.7): the scripted models answer each kind of call the browser tests make,
the services build no real client, and the browser tests' backend starts with no secret of
the developer's."""

import asyncio
import os
import sys

import pytest

from app.agents.schemas import MentalReply, NutritionReply, PhysicalReply, RouterReply
from app.config import settings as settings_module
from app.orchestration import fake_mode, services
from app.providers import GenerateOptions, ToolResult, Turn
from app.providers.fake import FakeCall
from tests.e2e import server

pytestmark = pytest.mark.unit
OPTIONS = GenerateOptions(model="gpt-6-luna", max_output_tokens=300)


def _call(message, schema, *more, tools=None):
    return FakeCall([Turn("holos", "profile"), Turn("user", message), *more], OPTIONS, None,
                    tools, schema)


@pytest.mark.parametrize(("message", "agents"), [
    ("Give me a leg workout for today", ["physical"]),
    ("I had a dal lunch, how much protein?", ["nutrition"]),
    ("Work stress is getting to me", ["mental"]),
])
def test_the_router_picks_the_coach_from_the_message(message, agents):
    routed = fake_mode.respond(_call(message, RouterReply)).parsed
    assert (routed.kind, routed.agents) == ("coaching", agents)


def test_anything_else_gets_holos_own_greeting():
    routed = fake_mode.respond(_call("hello there", RouterReply)).parsed
    assert routed.kind == "greeting" and routed.agents == [] and routed.reply


def test_the_exercise_coach_drops_the_squats_once_the_gate_sends_the_plan_back():
    first = fake_mode.respond(_call("a leg workout", PhysicalReply)).parsed
    assert [i.catalogue_id for i in first.items] == ["back_squat", "glute_bridge"]
    again = fake_mode.respond(_call("a leg workout", PhysicalReply, Turn(
        "holos", f"{fake_mode.BLOCKED} and these items are not allowed: back_squat."))).parsed
    assert [i.catalogue_id for i in again.items] == ["glute_bridge"]


def test_the_food_coach_searches_and_logs_in_one_round_then_replies_with_the_source():
    tools = [object()]
    first = fake_mode.respond(_call("my dal lunch", NutritionReply, tools=tools))
    assert [c.name for c in first.tool_calls] == ["web_search", "log_meal"]
    assert first.parsed is None
    done = fake_mode.respond(_call("my dal lunch", NutritionReply,
                                   ToolResult("fake-1", "web_search", {"status": "ok"}),
                                   tools=tools)).parsed
    assert done.kind == "log_ack" and done.source_ids == ["s1"]


def test_the_mental_coach_and_the_summary_answer_too():
    assert isinstance(fake_mode.respond(_call("stress", MentalReply)).parsed, MentalReply)
    assert fake_mode.respond(_call("both", None)).text == ""


def test_the_person_message_is_their_last_turn_not_their_history():
    call = FakeCall([Turn("user", "[Sat · already answered] a leg workout"),
                     Turn("assistant", "Done."), Turn("user", "hello")], OPTIONS, None, None,
                    RouterReply)
    assert fake_mode.respond(call).parsed.kind == "greeting"


def test_a_fake_provider_answers_for_as_long_as_the_server_runs():
    provider = fake_mode.fake_provider()
    for _ in range(50):
        asyncio.run(provider.generate([Turn("user", "hi")], options=OPTIONS, schema=RouterReply))
    assert provider.calls == []  # not kept: a server would grow them without end


def test_fake_mode_builds_no_real_client(monkeypatch):
    monkeypatch.setattr(settings_module, "load_dotenv", lambda: None)
    for name in settings_module.SERVICE_KEYS:
        monkeypatch.delenv(name, raising=False)
    for name, value in server.environment("postgresql://u:p@localhost/x_e2e", "http://a:1",
                                          "http://b:2").items():
        monkeypatch.setenv(name, value)
    monkeypatch.setitem(sys.modules, "app.providers.openai", None)  # importing it would fail
    monkeypatch.setitem(sys.modules, "tavily", None)
    services.get_services.cache_clear()
    try:
        built = services.get_services()
    finally:
        services.get_services.cache_clear()
    assert built.breaker is not None
    assert isinstance(built.search._client, fake_mode.FakeSearchClient)


# --- The browser tests' backend (tests/e2e/server.py) ---


def test_only_the_e2e_line_of_the_env_file_is_read(tmp_path, monkeypatch):
    monkeypatch.delenv(server.NAME, raising=False)
    env = tmp_path / ".env"
    env.write_text('OPENAI_API_KEY="sk-real"\nE2E_DATABASE_URL="postgresql://u:p@h/holos_e2e"\n'
                   "TAVILY_API_KEY=tvly-real\n")
    assert server.database_url(env) == "postgresql://u:p@h/holos_e2e"


@pytest.mark.parametrize("name", ["holos_db", "holos_test", "holos_e2e_old", ""])
def test_a_database_not_named_for_e2e_is_never_emptied(monkeypatch, name):
    monkeypatch.setenv(server.NAME, f"postgresql://u:p@localhost:5432/{name}")
    with pytest.raises(SystemExit, match="_e2e"):
        server.database_url()


def test_the_server_environment_carries_nothing_from_the_shell(monkeypatch):
    for name in settings_module.SERVICE_KEYS:
        monkeypatch.setenv(name, "from-the-shell")
    monkeypatch.setenv("SESSION_SECRET", "the-developer-s-own-session-secret-value")
    env = server.environment("postgresql://u:p@h/holos_e2e", "http://localhost:3100",
                             "http://localhost:8100")
    assert "from-the-shell" not in env.values()
    assert not set(settings_module.SERVICE_KEYS) & set(env)
    assert env["SESSION_SECRET"] != os.environ["SESSION_SECRET"]
    assert set(env) - set(server.KEEP) == {
        "LLM_MODE", "ENVIRONMENT", "DATABASE_URL", "APP_ORIGIN", "API_ORIGIN", "TRUSTED_PROXY",
        "LOG_LEVEL", "SESSION_SECRET", "IP_SALT_SECRET", "TURNSTILE_SECRET_KEY",
        "TURNSTILE_INTERACTIVE_SECRET_KEY"}
    # Two runs never share a secret
    again = server.environment("postgresql://u:p@h/holos_e2e", "a", "b")
    assert again["SESSION_SECRET"] != env["SESSION_SECRET"]
