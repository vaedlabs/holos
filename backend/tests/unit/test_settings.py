"""Settings is the app's one reader of the environment (R10): the database, the model and
search keys, the photo store and the log level are checked once, at start-up, with an error
that names what's wrong."""

import pytest

from app.config import settings as module
from app.config.settings import ObjectStore, SettingsError

BASE = {
    "SESSION_SECRET": "s" * 40, "IP_SALT_SECRET": "i" * 40,
    "APP_ORIGIN": "http://localhost:3000", "API_ORIGIN": "http://localhost:8000",
    "TRUSTED_PROXY": "none", "TURNSTILE_SECRET_KEY": "x", "TURNSTILE_INTERACTIVE_SECRET_KEY": "y",
    "DATABASE_URL": "postgresql://u:p@localhost:5432/x", "OPENAI_API_KEY": "sk-test",
    "TAVILY_API_KEY": None, "LOG_LEVEL": None, "OBJECT_STORE_URL": None,
    "OBJECT_STORE_BUCKET": None, "OBJECT_STORE_KEY": None, "OBJECT_STORE_SECRET": None,
    "OBJECT_STORE_REGION": None, "LOG_FORMAT": None, "LLM_MODE": None, "ENVIRONMENT": None,
}
# A fake run's environment: everything but the outside services' keys (P5.7)
FAKE = {"LLM_MODE": "fake", "OPENAI_API_KEY": None}


@pytest.fixture
def load(monkeypatch):
    monkeypatch.setattr(module, "load_dotenv", lambda: None)  # this environment only, no .env

    def load(**changes):
        for name, value in {**BASE, **changes}.items():
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)
        return module.load_settings()

    return load


@pytest.mark.parametrize("name", ["DATABASE_URL", "OPENAI_API_KEY"])
def test_the_database_and_the_model_key_are_required(load, name):
    with pytest.raises(SettingsError, match=name):
        load(**{name: None})
    with pytest.raises(SettingsError, match=name):
        load(**{name: "  "})


def test_without_a_tavily_key_web_search_is_off(load):
    assert load().tavily_api_key is None
    assert load(TAVILY_API_KEY=" ").tavily_api_key is None
    assert load(TAVILY_API_KEY="tvly-x").tavily_api_key == "tvly-x"


def test_no_object_store_url_means_the_local_folder(load):
    assert load().object_store is None


def test_half_an_object_store_names_what_is_missing(load):
    with pytest.raises(SettingsError) as error:
        load(OBJECT_STORE_URL="https://s3.example.com", OBJECT_STORE_BUCKET="photos")
    assert "OBJECT_STORE_KEY" in str(error.value)
    assert "OBJECT_STORE_SECRET" in str(error.value)
    assert "OBJECT_STORE_BUCKET" not in str(error.value)


def test_a_whole_object_store_reads_with_its_region(load):
    whole = {"OBJECT_STORE_URL": "https://s3.example.com", "OBJECT_STORE_BUCKET": "photos",
             "OBJECT_STORE_KEY": "k", "OBJECT_STORE_SECRET": "s"}
    assert load(**whole).object_store == ObjectStore("https://s3.example.com", "photos", "k", "s",
                                                     "auto")
    assert load(**whole, OBJECT_STORE_REGION="eu-west-1").object_store.region == "eu-west-1"


def test_the_log_level_is_a_logging_level(load):
    assert load().log_level == "INFO"
    assert load(LOG_LEVEL="debug").log_level == "DEBUG"
    for bad in ("LOUD", "NOTSET", "10", ""):
        with pytest.raises(SettingsError, match="LOG_LEVEL"):
            load(LOG_LEVEL=bad or " ")


def test_printing_settings_shows_no_secret(load):
    """A log line, an error message or a failed test's diff that includes Settings must not
    write out a key or a password (security check before R10a's commit)."""
    secrets = {"SESSION_SECRET": "SESSION" + "s" * 40, "IP_SALT_SECRET": "SALTVALUE" + "i" * 40,
               "TURNSTILE_SECRET_KEY": "TURNSTILE-SECRET",
               "TURNSTILE_INTERACTIVE_SECRET_KEY": "TI-SECRET",
               "DATABASE_URL": "postgresql://u:DB-PASSWORD@h:5432/d",
               "OPENAI_API_KEY": "sk-OPENAI-KEY",
               "TAVILY_API_KEY": "tvly-TAVILY-KEY", "OBJECT_STORE_URL": "https://s3.example.com",
               "OBJECT_STORE_BUCKET": "photos", "OBJECT_STORE_KEY": "STORE-KEY",
               "OBJECT_STORE_SECRET": "STORE-SECRET"}
    shown = repr(load(**secrets))
    for value in ("SESSION", "SALTVALUE", "TURNSTILE-SECRET", "TI-SECRET", "DB-PASSWORD",
                  "sk-OPENAI-KEY", "tvly-TAVILY-KEY", "STORE-KEY", "STORE-SECRET"):
        assert value not in shown
    assert "https://s3.example.com" in shown and "photos" in shown  # what isn't secret still shows


def test_the_log_format_is_text_or_json(load):
    assert load().log_format == "text"
    assert load(LOG_FORMAT=" JSON ").log_format == "json"
    with pytest.raises(SettingsError, match="LOG_FORMAT"):
        load(LOG_FORMAT="xml")


def test_web_search_on_says_only_whether_there_is_a_key(load):
    assert load().web_search_on is False
    assert load(TAVILY_API_KEY="tvly-x").web_search_on is True


# --- LLM_MODE (C.9, P5.7) ---


def test_the_mode_is_real_unless_fake_is_asked_for(load):
    assert load().llm_mode == "real"
    assert load(LLM_MODE=" Real ").llm_mode == "real"
    with pytest.raises(SettingsError, match="LLM_MODE must be real or fake"):
        load(LLM_MODE="mock")


def test_a_fake_run_holds_no_outside_service_key(load):
    settings = load(**FAKE)
    assert settings.llm_mode == "fake"
    assert settings.openai_api_key is None and settings.tavily_api_key is None
    assert settings.object_store is None


@pytest.mark.parametrize("name", ["OPENAI_API_KEY", "TAVILY_API_KEY", "OBJECT_STORE_URL",
                                  "OBJECT_STORE_KEY", "OBJECT_STORE_SECRET"])
def test_a_fake_run_with_a_key_set_does_not_start(load, name):
    """A key in a fake run's environment could still be spent or leaked: refused, and the
    error names the variable, never its value."""
    with pytest.raises(SettingsError, match=name) as error:
        load(**{**FAKE, name: "KEY-VALUE-123"})
    assert "KEY-VALUE-123" not in str(error.value)


@pytest.mark.parametrize("environment", ["production", "prod", "staging"])
def test_a_fake_run_starts_only_in_development_test_or_e2e(load, environment):
    with pytest.raises(SettingsError, match="ENVIRONMENT"):
        load(**FAKE, ENVIRONMENT=environment)
    for allowed in ("development", "test", "e2e"):
        assert load(**FAKE, ENVIRONMENT=allowed).llm_mode == "fake"


def test_a_fake_run_reads_no_env_file(load, monkeypatch):
    """.env holds the developer's real keys: a fake run is given its whole environment."""
    loaded = []
    monkeypatch.setattr(module, "load_dotenv", lambda: loaded.append(True))
    load(**FAKE)
    assert loaded == []
    load()
    assert loaded == [True]


def test_fake_written_in_the_env_file_still_refuses_its_keys(load, monkeypatch):
    """LLM_MODE=fake in .env itself: the file is read, so the keys beside it stop the start."""
    def dotenv():
        monkeypatch.setenv("LLM_MODE", "fake")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-in-the-file")

    monkeypatch.setattr(module, "load_dotenv", dotenv)
    with pytest.raises(SettingsError, match="OPENAI_API_KEY"):
        load(OPENAI_API_KEY=None)
