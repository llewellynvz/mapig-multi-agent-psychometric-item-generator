from __future__ import annotations

import http.client
import io
import ipaddress
import json
import logging
import os
import re
import stat
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import urlsplit

from dotenv import dotenv_values
from dotenv.parser import parse_stream
from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from backend.settings import settings

router = APIRouter()
log = logging.getLogger("lmaig.setup")

LOCAL_URL = "http://127.0.0.1:11434/v1"
OPENROUTER_URL = "https://openrouter.ai/api/v1"
KEY_PATTERN = re.compile(r"[A-Za-z0-9._\-:]{1,300}")
KEY_VARS = {"claude": "CLAUDE_API_KEY", "openai": "OPENAI_API_KEY",
            "perplexity": "PERPLEXITY_API_KEY", "openalex": "OPENALEX_API_KEY"}
NEEDED_KEYS = {"claude": ("claude", "openai"), "mock": ("claude", "openai"), "openai": ("openai",)}
MODEL_CHOICES = {"main": ("CLAUDE_MAIN_MODEL", ("claude-sonnet-4-6", "claude-sonnet-5-5")),
                 "validator": ("VALIDATOR_MODEL", ("claude-opus-4-6", "claude-opus-5-5"))}
FIXED_MODELS = ("AUX_OPENAI_MODEL", "CHATGPT_CRITIC_MODEL", "EMBEDDING_MODEL")
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
LOCAL_PROBLEM: list[str] = []
_STATE = {"restart_needed": False}
_SAVE_LOCK = threading.Lock()


def env_path() -> Path:
    return Path.cwd() / ".env"


def read_env() -> Dict[str, str]:
    path = env_path()
    if not path.exists():
        return {}
    return {name.upper(): value or "" for name, value in dotenv_values(path, encoding="utf-8-sig").items()}


def write_env(updates: Dict[str, Optional[str]]) -> None:
    path = env_path()
    text = ""
    if path.exists():
        with path.open(encoding="utf-8-sig", newline="") as f:
            text = f.read()
    newline = "\r\n" if "\r\n" in text else "\n"
    out, done = [], set()
    for binding in parse_stream(io.StringIO(text)):
        name = (binding.key or "").upper()
        if name not in updates:
            out.append(binding.original.string)
            continue
        if name not in done and updates[name] is not None:
            out.append(f"{name}={updates[name]}{newline}")
        done.add(name)
    body = "".join(out)
    if body and not body.endswith("\n"):
        body += newline
    body += "".join(f"{name}={value}{newline}" for name, value in updates.items() if name not in done and value is not None)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".env.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(body)
        if path.exists() and os.name != "nt":
            os.chmod(tmp, stat.S_IMODE(path.stat().st_mode))
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.2)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _local_origins() -> set[str]:
    return {o for o in settings.cors_origins() if urlsplit(o).hostname in LOCAL_HOSTS}


def _allowed_hosts() -> set[str]:
    port = os.environ.get("BACKEND_PORT", "8000")
    return {f"{host}:{port}" for host in ("localhost", "127.0.0.1", "[::1]")}


def _guard(request: Request, writing: bool = False) -> None:
    if os.environ.get("MAPIG_SETUP_ENABLED") != "1":
        raise HTTPException(status_code=404)
    try:
        loopback = ipaddress.ip_address(request.client.host).is_loopback
    except (AttributeError, ValueError):
        loopback = False
    if not loopback or request.headers.get("host") not in _allowed_hosts():
        raise HTTPException(status_code=403, detail="Setup is only available on this computer.")
    origin = request.headers.get("origin")
    if ((writing or origin is not None) and origin not in _local_origins()) or (
            writing and not request.headers.get("content-type", "").startswith("application/json")):
        raise HTTPException(status_code=403, detail="Setup is only available from the MAPIG page on this computer.")


def _system_value(name: str) -> Optional[str]:
    return next((value for key, value in os.environ.items() if key.upper() == name), None)


def _present(name: str, saved: Dict[str, str]) -> bool:
    value = _effective(name, saved)
    return bool(value) and not value.endswith("...")


def _effective(name: str, saved: Dict[str, str]) -> Optional[str]:
    system = _system_value(name)
    return system if system is not None else saved.get(name)


def _local_url(saved: Dict[str, str]) -> Optional[str]:
    return _effective("LOCAL_LLM_BASE_URL", saved)


def ollama_root(url: str) -> str:
    return url.removesuffix("/").removesuffix("/v1")


def find_model(model: str, tags: list[str]) -> Optional[str]:
    return next((name for name in (model, f"{model}:latest") if name in tags), None)


def _ollama_models(base_url: str, timeout: float) -> Optional[list[str]]:
    try:
        with urllib.request.urlopen(ollama_root(base_url) + "/api/tags", timeout=timeout) as r:
            return [m.get("name", "") for m in json.load(r).get("models", [])]
    except (OSError, ValueError, AttributeError, TypeError, http.client.HTTPException):
        return None


def _missing_local_models(saved: Dict[str, str], tags: list[str]) -> list[str]:
    wanted = (_effective("LOCAL_LLM_MODEL", saved) or settings.LOCAL_LLM_MODEL,
              _effective("LOCAL_EMBEDDING_MODEL", saved) or settings.LOCAL_EMBEDDING_MODEL)
    return [m for m in wanted if find_model(m, tags) is None]


def _status() -> dict:
    saved = read_env()
    local_url = _local_url(saved)
    tags = _ollama_models(local_url or LOCAL_URL, timeout=1)
    keys = {provider: {"found": _present(var, saved), "from_system": _system_value(var) is not None}
            for provider, var in KEY_VARS.items()}
    running = "local" if settings.LOCAL_LLM_BASE_URL else ("mock" if settings.APP_MODE == "mock" else "paid")
    mock_on_purpose = running == "mock" and _system_value("APP_MODE") is not None
    needed = () if mock_on_purpose else NEEDED_KEYS.get(settings.APP_MODE, ())
    no_search = settings.SEARCH_PROVIDER in ("perplexity", "hybrid") and not keys["perplexity"]["found"]
    paid_gaps = (running == "mock" and not mock_on_purpose) or any(not keys[p]["found"] for p in needed) or (
        running == "paid" and no_search)
    return {
        "running_mode": running,
        "saved_mode": "local" if local_url else "paid",
        "claude_route": "openrouter" if "openrouter.ai" in (_effective("CLAUDE_BASE_URL", saved) or "") else "anthropic",
        "keys": keys,
        "models": {slot: {"value": _effective(var, saved) or getattr(settings, var), "choices": list(choices),
                          "from_system": _system_value(var) is not None}
                   for slot, (var, choices) in MODEL_CHOICES.items()},
        "fixed_models": {var: _effective(var, saved) or getattr(settings, var) for var in FIXED_MODELS},
        "ollama_running": tags is not None,
        "ollama_missing_models": _missing_local_models(saved, tags) if tags is not None else [],
        "local_problem": LOCAL_PROBLEM[0] if LOCAL_PROBLEM else None,
        "env_path": str(env_path()),
        "restart_needed": _STATE["restart_needed"],
        "needs_setup": bool(LOCAL_PROBLEM) or (not local_url and paid_gaps),
    }


@router.get("/v1/setup-status")
def setup_status(request: Request):
    _guard(request)
    return _status()


def _bad(detail: str) -> HTTPException:
    return HTTPException(status_code=400, detail=detail)


def _check_body(body) -> None:
    if not isinstance(body, dict) or body.get("mode") not in ("local", "paid"):
        raise _bad("Choose local or paid.")
    if body.get("claude_route") not in (None, "anthropic", "openrouter"):
        raise _bad("Choose Anthropic or OpenRouter for Claude.")
    keys = body.get("keys") or {}
    if not isinstance(keys, dict) or set(keys) - set(KEY_VARS):
        raise _bad("Unknown key field.")
    for provider, value in keys.items():
        if not isinstance(value, str) or (value and not KEY_PATTERN.fullmatch(value)):
            raise _bad(f"The {provider} key has characters a key cannot have.")
    models = body.get("models") or {}
    if not isinstance(models, dict) or any(
            slot not in MODEL_CHOICES or name not in MODEL_CHOICES[slot][1] for slot, name in models.items()):
        raise _bad("Choose a model from the list.")


def _paid_updates(body: dict, saved: Dict[str, str]) -> Dict[str, Optional[str]]:
    keys = body.get("keys") or {}
    app_mode = saved.get("APP_MODE", "").lower()
    if app_mode == "azure":
        raise _bad("This .env sets APP_MODE=azure. This window sets up Claude with OpenAI, so change .env by hand.")
    updates: Dict[str, Optional[str]] = {"LOCAL_LLM_BASE_URL": None, "APP_MODE": "claude", "ITEM_WRITER_BASE_URL": None}
    if body.get("claude_route") == "openrouter":
        updates["CLAUDE_BASE_URL"] = OPENROUTER_URL
    elif body.get("claude_route") == "anthropic" and "openrouter.ai" in (_effective("CLAUDE_BASE_URL", saved) or ""):
        updates["CLAUDE_BASE_URL"] = None
    new_perplexity = bool(keys.get("perplexity"))
    has_perplexity = new_perplexity or _present("PERPLEXITY_API_KEY", saved)
    provider = saved.get("SEARCH_PROVIDER", "").lower()
    if _system_value("SEARCH_PROVIDER") is None and (
            not provider or (provider == "openalex" and new_perplexity)
            or (provider in ("perplexity", "hybrid") and not has_perplexity)):
        updates["SEARCH_PROVIDER"] = "perplexity" if has_perplexity else "openalex"
    missing = [p for p in ("claude", "openai") if not keys.get(p) and not _present(KEY_VARS[p], saved)]
    if missing:
        raise _bad(f"Paid mode needs a key for {' and '.join(missing)}.")
    updates.update({MODEL_CHOICES[slot][0]: name for slot, name in (body.get("models") or {}).items()})
    return updates


def _save(body: dict) -> dict:
    with _SAVE_LOCK:
        saved = read_env()
        updates: Dict[str, Optional[str]] = {KEY_VARS[p]: v for p, v in (body.get("keys") or {}).items() if v}
        if body["mode"] == "local":
            local_url = _local_url(saved)
            tags = _ollama_models(local_url or LOCAL_URL, timeout=5)
            if tags is None:
                raise _bad("Ollama is not running. Start Ollama, then save again.")
            missing = _missing_local_models(saved, tags)
            if missing:
                raise _bad(f"Ollama has no model {', '.join(missing)}. See the README section on local mode.")
            if not _system_value("LOCAL_LLM_BASE_URL"):
                updates["LOCAL_LLM_BASE_URL"] = local_url or LOCAL_URL
        else:
            updates.update(_paid_updates(body, saved))
        in_system = sorted(name for name, value in updates.items()
                           if _system_value(name) not in (None, value or ""))
        if in_system:
            raise HTTPException(status_code=409, detail=(
                f"{', '.join(in_system)} is set in your system settings, which MAPIG reads before .env. "
                "Remove it there first."))
        try:
            write_env(updates)
        except OSError as exc:
            log.warning("SETUP_WRITE_FAILED %s", type(exc).__name__)
            raise HTTPException(status_code=409, detail=(
                "MAPIG could not write .env. Check that it is not read-only or open in another program, then save again."))
        _STATE["restart_needed"] = True
        log.info("SETUP_SAVED mode=%s variables=%s", body["mode"], ",".join(sorted(updates)))
        note = "MAPIG now writes items with Claude (APP_MODE was openai)." if saved.get("APP_MODE", "").lower() == "openai" and body["mode"] == "paid" else None
        return {"saved": sorted(updates), "restart_needed": True, "note": note}


@router.post("/v1/setup")
async def save_setup(request: Request):
    _guard(request, writing=True)
    try:
        body = json.loads(await request.body())
    except ValueError:
        raise _bad("The request was not valid JSON.")
    _check_body(body)
    return await run_in_threadpool(_save, body)
