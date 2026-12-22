import http.client
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import main, setup_api
from backend.schemas import UserRequest
from backend.settings import settings

CLAUDE_KEY = "sk-ant-fake0001claude"
OPENAI_KEY = "sk-proj-fake0002openai"
ORIGIN = "http://localhost:3000"
WRITTEN = ("LOCAL_LLM_BASE_URL", "APP_MODE", "CLAUDE_BASE_URL", "ITEM_WRITER_BASE_URL", "SEARCH_PROVIDER",
           *setup_api.KEY_VARS.values(), *(var for var, _ in setup_api.MODEL_CHOICES.values()))
MODELS = [f"{settings.LOCAL_LLM_MODEL}:latest", f"{settings.LOCAL_EMBEDDING_MODEL}:latest"]
REAL_OLLAMA_MODELS = setup_api._ollama_models


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for name in (*WRITTEN, *setup_api.FIXED_MODELS, "MAPIG_SETUP_ENABLED", "BACKEND_PORT"):
        monkeypatch.setenv(name, "restored after the test")
        monkeypatch.delenv(name)
    monkeypatch.setenv("MAPIG_SETUP_ENABLED", "1")
    monkeypatch.setattr(settings, "LOCAL_LLM_BASE_URL", None)
    monkeypatch.setattr(settings, "APP_MODE", "mock")
    monkeypatch.setattr(settings, "SEARCH_PROVIDER", "openalex")
    monkeypatch.setattr(settings, "CORS_ORIGINS", ORIGIN)
    monkeypatch.setattr(setup_api, "_STATE", {"restart_needed": False})
    monkeypatch.setattr(setup_api, "LOCAL_PROBLEM", [])
    monkeypatch.setattr(setup_api, "_ollama_models", lambda url, timeout: MODELS)
    return tmp_path / ".env"


def _client(host="127.0.0.1"):
    return TestClient(main.app, base_url="http://localhost:8000", client=(host, 50000))


def _save(body, client=None, **headers):
    sent = {"origin": ORIGIN, **headers}
    return (client or _client()).post("/v1/setup", json=body, headers=sent)


def _status(**headers):
    return _client().get("/v1/setup-status", headers=headers)


def _paid(**keys):
    return {"mode": "paid", "claude_route": "anthropic", "keys": {"claude": CLAUDE_KEY, "openai": OPENAI_KEY, **keys}}


def test_setup_is_hidden_unless_run_dev_enables_it(env, monkeypatch):
    monkeypatch.delenv("MAPIG_SETUP_ENABLED")
    assert _status().status_code == 404
    assert _save(_paid()).status_code == 404
    assert not env.exists()


@pytest.mark.parametrize("client_host, host_header", [("203.0.113.5", None), ("127.0.0.1", "attacker.example:8000")])
def test_setup_refuses_other_computers_and_rebound_hosts(env, client_host, host_header):
    headers = {"host": host_header} if host_header else {}
    assert _client(client_host).get("/v1/setup-status", headers=headers).status_code == 403
    assert _save(_paid(), client=_client(client_host), **headers).status_code == 403
    assert not env.exists()


@pytest.mark.parametrize("origin", [None, "null", "https://attacker.example"])
def test_save_refuses_requests_from_other_pages(env, origin):
    headers = {"origin": origin} if origin else {}
    response = _client().post("/v1/setup", json=_paid(), headers=headers)
    assert response.status_code == 403
    assert not env.exists()


def test_status_refuses_other_pages_but_not_direct_visits(env):
    assert _status(origin="https://lmaig-langgraph-attacker.vercel.app").status_code == 403
    assert _status(origin=ORIGIN).status_code == 200
    assert _status().status_code == 200


def test_a_deployed_site_in_cors_origins_cannot_save(env, monkeypatch):
    monkeypatch.setattr(settings, "CORS_ORIGINS", f"{ORIGIN},https://mapig.example.org")
    assert _save(_paid(), origin="https://mapig.example.org").status_code == 403
    assert not env.exists()


def test_save_refuses_a_form_post(env):
    response = _client().post("/v1/setup", content="mode=paid", headers={"origin": ORIGIN, "content-type": "text/plain"})
    assert response.status_code == 403


def test_status_says_yes_or_no_and_never_shows_a_key(env, monkeypatch):
    env.write_text(f"CLAUDE_API_KEY={CLAUDE_KEY}\n", encoding="utf-8")
    monkeypatch.setenv("PERPLEXITY_API_KEY", "pplx-fake0003")
    status = _status()
    body = status.json()
    assert body["keys"]["claude"] == {"found": True, "from_system": False}
    assert body["keys"]["perplexity"] == {"found": True, "from_system": True}
    assert body["keys"]["openai"]["found"] is False
    assert (body["running_mode"], body["saved_mode"], body["needs_setup"]) == ("mock", "paid", True)
    assert CLAUDE_KEY not in status.text and "pplx-fake0003" not in status.text


@pytest.mark.parametrize("app_mode, lines, needs_setup", [
    ("claude", f"CLAUDE_API_KEY={CLAUDE_KEY}\nOPENAI_API_KEY={OPENAI_KEY}\n", False),
    ("claude", f"CLAUDE_API_KEY={CLAUDE_KEY}\n", True),
    ("claude", f"CLAUDE_API_KEY=sk-ant-...\nOPENAI_API_KEY={OPENAI_KEY}\n", True),
    ("claude", f"CLAUDE_API_KEY= # paste here\nOPENAI_API_KEY={OPENAI_KEY}\n", True),
    ("openai", f"OPENAI_API_KEY={OPENAI_KEY}\n", False),
    ("azure", "", False),
])
def test_status_asks_for_setup_only_when_a_needed_key_is_missing(env, monkeypatch, app_mode, lines, needs_setup):
    monkeypatch.setattr(settings, "APP_MODE", app_mode)
    env.write_text(lines, encoding="utf-8")
    body = _status().json()
    assert body["running_mode"] == "paid"
    assert body["needs_setup"] is needs_setup


def test_status_asks_for_setup_when_search_needs_a_missing_perplexity_key(env, monkeypatch):
    monkeypatch.setattr(settings, "APP_MODE", "claude")
    monkeypatch.setattr(settings, "SEARCH_PROVIDER", "perplexity")
    env.write_text(f"CLAUDE_API_KEY={CLAUDE_KEY}\nOPENAI_API_KEY={OPENAI_KEY}\n", encoding="utf-8")
    assert _status().json()["needs_setup"] is True


def test_mock_mode_started_on_purpose_does_not_ask_for_setup(env, monkeypatch):
    monkeypatch.setenv("APP_MODE", "mock")
    assert _status().json()["needs_setup"] is False


def test_status_in_local_mode(env, monkeypatch):
    monkeypatch.setattr(settings, "LOCAL_LLM_BASE_URL", setup_api.LOCAL_URL)
    monkeypatch.setattr(setup_api, "_ollama_models", lambda url, timeout: MODELS[:1])
    env.write_text(f"LOCAL_LLM_BASE_URL={setup_api.LOCAL_URL}\nCLAUDE_BASE_URL={setup_api.OPENROUTER_URL}\n", encoding="utf-8")
    body = _status().json()
    assert (body["running_mode"], body["saved_mode"], body["claude_route"]) == ("local", "local", "openrouter")
    assert body["ollama_missing_models"] == [settings.LOCAL_EMBEDDING_MODEL]
    assert body["needs_setup"] is False


def test_ollama_model_list_is_read_from_the_tags_address(monkeypatch):
    asked = []

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *args):
            return b'{"models": [{"name": "a:latest"}]}'

    def fake_urlopen(url, timeout):
        asked.append((url, timeout))
        return Reply()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert REAL_OLLAMA_MODELS("http://127.0.0.1:11434/v1/", timeout=1) == ["a:latest"]
    assert asked == [("http://127.0.0.1:11434/api/tags", 1)]


def test_an_odd_tags_reply_reads_as_not_running(monkeypatch):
    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *args):
            return b'{"models": null}'

    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout: Reply())
    assert REAL_OLLAMA_MODELS(setup_api.LOCAL_URL, timeout=1) is None


@pytest.mark.parametrize("error", [OSError("refused"), http.client.BadStatusLine("x"), http.client.InvalidURL("x")])
def test_ollama_errors_read_as_not_running(monkeypatch, error):
    def fail(url, timeout):
        raise error

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    assert REAL_OLLAMA_MODELS(setup_api.LOCAL_URL, timeout=1) is None


def test_saving_paid_mode_with_anthropic(env, caplog):
    env.write_text(f"LOCAL_LLM_BASE_URL=http://localhost:11434/v1\nCLAUDE_BASE_URL={setup_api.OPENROUTER_URL}\n", encoding="utf-8")
    with caplog.at_level(logging.DEBUG):
        response = _save(_paid())
    assert response.status_code == 200
    saved = setup_api.read_env()
    assert saved == {"CLAUDE_API_KEY": CLAUDE_KEY, "OPENAI_API_KEY": OPENAI_KEY, "APP_MODE": "claude", "SEARCH_PROVIDER": "openalex"}
    assert CLAUDE_KEY not in response.text and CLAUDE_KEY not in caplog.text and OPENAI_KEY not in caplog.text
    assert _status().json()["restart_needed"] is True


def test_saving_paid_mode_with_openrouter_and_perplexity(env):
    env.write_text("ITEM_WRITER_BASE_URL=http://elsewhere\n", encoding="utf-8")
    body = _paid(perplexity="pplx-fake0003")
    body["claude_route"] = "openrouter"
    assert _save(body).status_code == 200
    saved = setup_api.read_env()
    assert saved["CLAUDE_BASE_URL"] == setup_api.OPENROUTER_URL
    assert saved["SEARCH_PROVIDER"] == "perplexity"
    assert "ITEM_WRITER_BASE_URL" not in saved


def test_search_switches_to_openalex_when_perplexity_has_no_key(env):
    env.write_text("SEARCH_PROVIDER=perplexity\nPERPLEXITY_API_KEY=\n", encoding="utf-8")
    assert _save(_paid()).status_code == 200
    assert setup_api.read_env()["SEARCH_PROVIDER"] == "openalex"


def test_a_new_perplexity_key_switches_search_back_to_perplexity(env):
    env.write_text("SEARCH_PROVIDER=openalex\n", encoding="utf-8")
    assert _save(_paid(perplexity="pplx-fake0003")).status_code == 200
    assert setup_api.read_env()["SEARCH_PROVIDER"] == "perplexity"


def test_the_anthropic_route_keeps_a_custom_claude_address(env):
    env.write_text("CLAUDE_BASE_URL=https://proxy.example/v1\n", encoding="utf-8")
    assert _save(_paid()).status_code == 200
    assert setup_api.read_env()["CLAUDE_BASE_URL"] == "https://proxy.example/v1"


def test_local_mode_set_in_the_system_is_not_written_again(env, monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_BASE_URL", setup_api.LOCAL_URL)
    assert _save({"mode": "local", "keys": {"openalex": "oa-fake0004"}}).status_code == 200
    assert setup_api.read_env() == {"OPENALEX_API_KEY": "oa-fake0004"}


def test_a_search_provider_set_in_the_system_does_not_block_the_save(env, monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "openalex")
    assert _save(_paid(perplexity="pplx-fake0003")).status_code == 200
    assert "SEARCH_PROVIDER" not in setup_api.read_env()


def test_an_empty_local_address_in_the_system_is_named(env, monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_BASE_URL", "")
    env.write_text(f"LOCAL_LLM_BASE_URL={setup_api.LOCAL_URL}\n", encoding="utf-8")
    assert _status().json()["saved_mode"] == "paid"
    response = _save({"mode": "local"})
    assert response.status_code == 409 and "LOCAL_LLM_BASE_URL" in response.json()["detail"]


@pytest.mark.parametrize("name, system, route, code", [
    ("CLAUDE_BASE_URL", setup_api.OPENROUTER_URL, "openrouter", 200),
    ("CLAUDE_BASE_URL", setup_api.OPENROUTER_URL, "anthropic", 409),
    ("CLAUDE_BASE_URL", "https://proxy.example/v1", "anthropic", 200),
    ("CLAUDE_BASE_URL", "https://proxy.example/v1", "openrouter", 409),
    ("CLAUDE_BASE_URL", "", "anthropic", 200),
    ("APP_MODE", "claude", "anthropic", 200),
    ("APP_MODE", "openai", "anthropic", 409),
    ("ITEM_WRITER_BASE_URL", "http://elsewhere", "anthropic", 409),
])
def test_a_system_value_blocks_the_save_only_when_it_conflicts(env, monkeypatch, name, system, route, code):
    monkeypatch.setenv(name, system)
    body = _paid()
    body["claude_route"] = route
    response = _save(body)
    assert response.status_code == code
    if code == 409:
        assert name in response.json()["detail"] and not env.exists()


def test_status_follows_system_values_over_env(env, monkeypatch):
    env.write_text(f"OPENAI_API_KEY={OPENAI_KEY}\nLOCAL_EMBEDDING_MODEL={settings.LOCAL_EMBEDDING_MODEL}\n", encoding="utf-8")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("LOCAL_EMBEDDING_MODEL", "other-embedder")
    body = _status().json()
    assert body["keys"]["openai"] == {"found": False, "from_system": True}
    assert body["ollama_missing_models"] == ["other-embedder"]


def test_status_reads_the_claude_route_from_the_system_too(env, monkeypatch):
    monkeypatch.setenv("CLAUDE_BASE_URL", setup_api.OPENROUTER_URL)
    assert _status().json()["claude_route"] == "openrouter"


@pytest.mark.parametrize("route", ["anthropic", "openrouter"])
def test_mapig_settings_load_what_the_window_saved(env, route):
    body = _paid(perplexity="pplx-fake0003")
    body["claude_route"] = route
    assert _save(body).status_code == 200
    loaded = type(settings)()
    assert (loaded.APP_MODE, loaded.SEARCH_PROVIDER, loaded.LOCAL_LLM_BASE_URL) == ("claude", "perplexity", None)
    assert (loaded.CLAUDE_API_KEY, loaded.OPENAI_API_KEY) == (CLAUDE_KEY, OPENAI_KEY)
    assert loaded.CLAUDE_BASE_URL == (setup_api.OPENROUTER_URL if route == "openrouter" else None)


def test_mapig_settings_load_local_mode_the_window_saved(env):
    env.write_text(f"APP_MODE=claude\nCLAUDE_API_KEY={CLAUDE_KEY}\n", encoding="utf-8")
    assert _save({"mode": "local"}).status_code == 200
    loaded = type(settings)()
    assert loaded.LOCAL_LLM_BASE_URL == setup_api.LOCAL_URL
    assert loaded.SEARCH_PROVIDER == "openalex" and loaded.CLAUDE_API_KEY != CLAUDE_KEY


def test_openai_mode_switches_to_claude_and_says_so(env):
    env.write_text("APP_MODE=openai\n", encoding="utf-8")
    response = _save(_paid())
    assert response.status_code == 200 and "APP_MODE was openai" in response.json()["note"]
    assert setup_api.read_env()["APP_MODE"] == "claude"


def test_azure_mode_is_left_alone(env):
    env.write_text("APP_MODE=azure\n", encoding="utf-8")
    response = _save(_paid())
    assert response.status_code == 400 and "azure" in response.json()["detail"]
    assert setup_api.read_env() == {"APP_MODE": "azure"}


def test_status_shows_the_models_in_use(env, monkeypatch):
    models = _status().json()["models"]
    assert models["main"] == {"value": settings.CLAUDE_MAIN_MODEL, "from_system": False,
                              "choices": ["claude-sonnet-4-6", "claude-sonnet-5-5"]}
    assert _status().json()["fixed_models"] == {var: getattr(settings, var) for var in setup_api.FIXED_MODELS}
    env.write_text("CLAUDE_MAIN_MODEL=claude-sonnet-4-5\nAUX_OPENAI_MODEL=gpt-5.2\n", encoding="utf-8")
    monkeypatch.setenv("VALIDATOR_MODEL", "claude-opus-5-5")
    body = _status().json()
    assert body["models"]["main"]["value"] == "claude-sonnet-4-5"
    assert body["models"]["validator"] == {"value": "claude-opus-5-5", "from_system": True,
                                           "choices": ["claude-opus-4-6", "claude-opus-5-5"]}
    assert body["fixed_models"]["AUX_OPENAI_MODEL"] == "gpt-5.2"


def test_a_chosen_model_is_saved_and_loaded(env):
    body = {**_paid(), "models": {"main": "claude-sonnet-5-5", "validator": "claude-opus-5-5"}}
    assert _save(body).status_code == 200
    loaded = type(settings)()
    assert (loaded.CLAUDE_MAIN_MODEL, loaded.VALIDATOR_MODEL) == ("claude-sonnet-5-5", "claude-opus-5-5")


def test_models_are_not_written_for_local_mode(env):
    assert _save({"mode": "local", "models": {"main": "claude-sonnet-5-5"}}).status_code == 200
    assert "CLAUDE_MAIN_MODEL" not in setup_api.read_env()


@pytest.mark.parametrize("models", [{"main": "claude-sonnet-4-5"}, {"validator": "claude-sonnet-4-6"},
                                    {"writer": "claude-sonnet-4-6"}, {"main": ["claude-sonnet-4-6"]}, "claude-sonnet-4-6"])
def test_only_listed_models_can_be_saved(env, models):
    response = _save({**_paid(), "models": models})
    assert response.status_code == 400 and response.json()["detail"] == "Choose a model from the list."
    assert not env.exists()


def test_a_model_set_in_the_system_blocks_a_different_choice(env, monkeypatch):
    monkeypatch.setenv("CLAUDE_MAIN_MODEL", "claude-sonnet-4-6")
    response = _save({**_paid(), "models": {"main": "claude-sonnet-5-5"}})
    assert response.status_code == 409 and "CLAUDE_MAIN_MODEL" in response.json()["detail"]


def test_paid_mode_needs_both_keys(env):
    response = _save({"mode": "paid", "claude_route": "anthropic", "keys": {"claude": CLAUDE_KEY}})
    assert response.status_code == 400 and "openai" in response.json()["detail"]
    assert not env.exists()


def test_an_empty_key_keeps_the_saved_one(env):
    env.write_text(f"OPENAI_API_KEY={OPENAI_KEY}\nCLAUDE_API_KEY={CLAUDE_KEY}\n", encoding="utf-8")
    assert _save({"mode": "paid", "keys": {"openai": "", "claude": ""}}).status_code == 200
    assert setup_api.read_env()["OPENAI_API_KEY"] == OPENAI_KEY


@pytest.mark.parametrize("bad", ["abc\nAPP_MODE=mock", "sk-a\n", "two words", "${HOME}", "a#b", "x" * 301, 'quote"d'])
def test_a_key_cannot_add_lines_or_tricks_to_env(env, bad):
    response = _save(_paid(openai=bad))
    assert response.status_code == 400
    assert bad not in response.text
    assert not env.exists()


@pytest.mark.parametrize("body", [{"mode": "cloud"}, {"mode": "paid", "keys": {"gemini": "k"}},
                                  {"mode": "paid", "claude_route": "elsewhere"}, ["paid"]])
def test_unknown_choices_are_refused(env, body):
    assert _save(body).status_code == 400
    assert not env.exists()


def test_invalid_json_is_refused_without_echo(env):
    response = _client().post("/v1/setup", content='{"keys": "sk-secret', headers={"origin": ORIGIN, "content-type": "application/json"})
    assert response.status_code == 400 and "sk-secret" not in response.text


def test_a_system_variable_blocks_the_save(env, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-from-system")
    response = _save(_paid())
    assert response.status_code == 409 and "OPENAI_API_KEY" in response.json()["detail"]
    assert "sk-from-system" not in response.text
    assert not env.exists()


def test_local_mode_needs_ollama_and_both_models(env, monkeypatch):
    monkeypatch.setattr(setup_api, "_ollama_models", lambda url, timeout: None)
    assert "not running" in _save({"mode": "local"}).json()["detail"]
    monkeypatch.setattr(setup_api, "_ollama_models", lambda url, timeout: MODELS[:1])
    assert settings.LOCAL_EMBEDDING_MODEL in _save({"mode": "local"}).json()["detail"]
    assert not env.exists()
    monkeypatch.setattr(setup_api, "_ollama_models", lambda url, timeout: MODELS)
    env.write_text(f"OPENAI_API_KEY={OPENAI_KEY}\n", encoding="utf-8")
    assert _save({"mode": "local"}).status_code == 200
    assert setup_api.read_env() == {"OPENAI_API_KEY": OPENAI_KEY, "LOCAL_LLM_BASE_URL": setup_api.LOCAL_URL}


def test_env_rewrite_keeps_other_lines_and_handles_odd_files(env):
    env.write_bytes(("﻿# my notes\r\nexport APP_MODE=claude\r\nOPENAI_API_KEY=old\r\nLOG_LEVEL=INFO\r\n"
                     "OPENAI_API_KEY=older\r\nSEARCH_PROVIDER=local\r\n").encode("utf-8"))
    assert _save(_paid()).status_code == 200
    text = env.read_bytes().decode("utf-8")
    assert text.startswith("# my notes\r\n") and "\n" not in text.replace("\r\n", "")
    assert text.count("OPENAI_API_KEY=") == 1 and "APP_MODE=claude" in text and "LOG_LEVEL=INFO" in text
    assert setup_api.read_env()["SEARCH_PROVIDER"] == "local"
    assert [p.name for p in env.parent.iterdir()] == [".env"]


def test_a_comment_after_a_value_is_not_part_of_it(env):
    env.write_text('APP_MODE=claude                 # or "openai" or "mock"\n', encoding="utf-8")
    assert setup_api.read_env()["APP_MODE"] == "claude"


def test_env_rewrite_matches_how_mapig_reads_env(env):
    env.write_text('local_llm_base_url=http://x\nNOTE="one\nOPENAI_API_KEY=not-a-key\n"\nA=1', encoding="utf-8")
    assert "OPENAI_API_KEY" not in setup_api.read_env()
    assert _save(_paid()).status_code == 200
    text = env.read_text(encoding="utf-8")
    assert "local_llm_base_url" not in text
    assert 'NOTE="one\nOPENAI_API_KEY=not-a-key\n"\nA=1\n' in text
    assert setup_api.read_env()["OPENAI_API_KEY"] == OPENAI_KEY


def test_a_locked_env_is_retried_then_reported(env, monkeypatch):
    real_replace, calls = setup_api.os.replace, []

    def locked(src, dst, fail_times):
        calls.append(dst)
        if len(calls) <= fail_times:
            raise PermissionError("in use")
        real_replace(src, dst)

    monkeypatch.setattr(setup_api.time, "sleep", lambda s: None)
    monkeypatch.setattr(setup_api.os, "replace", lambda s, d: locked(s, d, 2))
    assert _save(_paid()).status_code == 200 and len(calls) == 3

    calls.clear()
    env.write_text("A=1\n", encoding="utf-8")
    monkeypatch.setattr(setup_api.os, "replace", lambda s, d: locked(s, d, 99))
    response = _save(_paid())
    assert response.status_code == 409 and "read-only or open in another program" in response.json()["detail"]
    assert env.read_text(encoding="utf-8") == "A=1\n"
    assert [p.name for p in env.parent.iterdir()] == [".env"]


def test_a_read_only_env_is_replaced_on_linux_and_reported_on_windows(env, monkeypatch):
    monkeypatch.setattr(setup_api.time, "sleep", lambda s: None)
    env.write_text("A=1\n", encoding="utf-8")
    env.chmod(0o444)
    try:
        response = _save(_paid())
        names, mode, text = [p.name for p in env.parent.iterdir()], env.stat().st_mode & 0o777, env.read_text(encoding="utf-8")
    finally:
        env.chmod(0o644)
    if os.name == "nt":
        assert response.status_code == 409 and "read-only" in response.json()["detail"]
    else:
        assert response.status_code == 200 and mode == 0o444 and f"CLAUDE_API_KEY={CLAUDE_KEY}" in text
    assert names == [".env"]


def test_run_dev_stops_and_names_a_setting_that_cannot_load():
    code = "import shutil, sys; shutil.which = lambda name: sys.executable; import run_dev; sys.exit(run_dev.main())"
    out = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parents[1], stdin=subprocess.DEVNULL,
                         env={**os.environ, "PIPELINE_TIME_BUDGET_SECS": "fake0009"}, capture_output=True, text=True, timeout=60)

    assert out.returncode == 1 and "PIPELINE_TIME_BUDGET_SECS: Input should be a valid integer" in out.stderr
    assert "fake0009" not in out.stdout + out.stderr and "Traceback" not in out.stderr


def test_two_saves_at_once_keep_both_changes(env, monkeypatch):
    env.write_text(f"CLAUDE_API_KEY={CLAUDE_KEY}\nOPENAI_API_KEY={OPENAI_KEY}\n", encoding="utf-8")
    real_mkstemp = setup_api.tempfile.mkstemp

    def slow_mkstemp(**kwargs):
        time.sleep(0.05)
        return real_mkstemp(**kwargs)

    monkeypatch.setattr(setup_api.tempfile, "mkstemp", slow_mkstemp)
    bodies = [{"mode": "paid", "keys": {"perplexity": "pplx-fake0003"}}, {"mode": "paid", "keys": {"openalex": "oa-fake0004"}}]
    threads = [threading.Thread(target=setup_api._save, args=(b,)) for b in bodies]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    saved = setup_api.read_env()
    assert saved["PERPLEXITY_API_KEY"] == "pplx-fake0003" and saved["OPENALEX_API_KEY"] == "oa-fake0004"


@pytest.mark.parametrize("path", ["/v1/generate-items", "/v1/generate-items-stream", "/v1/run-evaluation"])
def test_runs_cannot_be_started_from_other_sites(env, monkeypatch, path):
    monkeypatch.setattr(setup_api, "LOCAL_PROBLEM", ["Stopped before any model call."])
    monkeypatch.setattr(main.app.state, "graph", object(), raising=False)
    monkeypatch.setattr(settings, "MAPIG_API_KEY", None)
    request = UserRequest(construct_name="Burnout", construct_definition="Prolonged exhaustion at work.",
                          target_population="Workers", response_scale="5-point frequency", item_count=9)
    body = request.model_dump(mode="json")
    other = _client().post(path, json=body, headers={"origin": "https://lmaig-langgraph-attacker.vercel.app"})
    own = _client().post(path, json=body, headers={"origin": ORIGIN})
    assert other.status_code == 403
    assert own.status_code == 503 and "Stopped before any model call" in own.json()["detail"]
    monkeypatch.delenv("MAPIG_SETUP_ENABLED")
    assert _client().post(path, json=body, headers={"origin": "https://elsewhere.example"}).status_code == 503


def test_startup_keeps_running_when_ollama_is_not_ready(env, monkeypatch):
    monkeypatch.setattr(settings, "LOCAL_LLM_BASE_URL", setup_api.LOCAL_URL)

    def not_ready():
        raise RuntimeError("Local mode: Ollama request /api/tags on localhost failed. Check that Ollama runs.")

    monkeypatch.setattr(main, "_check_local_models", not_ready)
    with _client() as client:
        assert client.get("/v1/setup-status").json()["needs_setup"] is True
        request = UserRequest(construct_name="Burnout", construct_definition="Prolonged exhaustion at work.",
                              target_population="Workers", response_scale="5-point frequency", item_count=9)
        response = client.post("/v1/generate-items-stream", json=request.model_dump(mode="json"))
    detail = response.json()["detail"]
    assert response.status_code == 503 and "Check that Ollama runs" in detail and "restart MAPIG" in detail

    monkeypatch.delenv("MAPIG_SETUP_ENABLED")
    monkeypatch.setattr(setup_api, "LOCAL_PROBLEM", [])
    with pytest.raises(RuntimeError, match="Check that Ollama runs"):
        with _client():
            pass
