from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# Frontend is now at root, not in subdirectory
FRONTEND_DIR = ROOT


def kill_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        try:
            os.kill(pid, 15)
        except ProcessLookupError:
            pass


def project_python() -> Path | None:
    for venv in (ROOT / ".venv", ROOT / "venv", ROOT.parent / "venv"):
        for exe in (venv / "Scripts" / "python.exe", venv / "bin" / "python"):
            if exe.exists():
                return exe
    return None


def same_file(a: str | Path, b: str | Path) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def settings_problem(error: ValueError | OSError) -> str:
    """The reason in words, without the values, which can hold a key."""
    if not hasattr(error, "errors"):
        return str(error)
    return " ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}." for e in error.errors(include_input=False))


def main() -> int:
    backend_host = os.environ.get("BACKEND_HOST", "127.0.0.1")
    backend_port = os.environ.get("BACKEND_PORT", "8000")
    frontend_port = os.environ.get("FRONTEND_PORT", "3000")

    npm = shutil.which("npm.cmd") or shutil.which("npm")
    if not npm:
        print("Could not find npm on PATH.", file=sys.stderr)
        return 1

    os.chdir(ROOT)
    if not all(importlib.util.find_spec(name) for name in ("langgraph", "uvicorn")):
        python = project_python()
        if python and not same_file(python, sys.executable):
            print(f"This Python lacks MAPIG's packages. Restarting with {python}")
            child = subprocess.Popen([str(python), str(Path(__file__).resolve()), *sys.argv[1:]])
            try:
                return child.wait()
            except KeyboardInterrupt:
                return child.wait()
        print(
            f"{sys.executable} lacks MAPIG's packages. Create a virtual environment in a folder named venv or .venv "
            "in this folder, install requirements.txt into it, and run run_dev.py again.",
            file=sys.stderr,
        )
        return 1
    try:
        from backend.settings import settings
    except (ValueError, OSError) as error:
        print(f"MAPIG's settings could not be loaded. {settings_problem(error)}", file=sys.stderr)
        return 1
    local_mode = bool(settings.LOCAL_LLM_BASE_URL)
    os.environ["MAPIG_SETUP_ENABLED"] = "1"
    if local_mode:
        mode = "local models via Ollama"
    elif settings.APP_MODE == "mock":
        mode = "mock, set in your shell" if any(k.upper() == "APP_MODE" for k in os.environ) else "not set up yet"
    else:
        mode = "paid APIs"
    print(f"Mode: {mode}. Change it in the browser under 'API & models'.")
    reload_flag = [] if local_mode else ["--reload"]
    backend_cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "backend.main:app",
        *reload_flag,
        "--host",
        backend_host,
        "--port",
        backend_port,
    ]

    frontend_cmd = [npm, "run", "dev", "--", "--port", frontend_port]

    print(f"Starting backend on http://{backend_host}:{backend_port}")
    backend = subprocess.Popen(backend_cmd, cwd=str(ROOT))

    print(f"Starting frontend on http://localhost:{frontend_port}")
    frontend_env = {**os.environ, "NEXT_TELEMETRY_DISABLED": "1"} if local_mode else None
    frontend = subprocess.Popen(frontend_cmd, cwd=str(FRONTEND_DIR), env=frontend_env)

    try:
        while True:
            if backend.poll() is not None:
                kill_tree(frontend.pid)
                return backend.returncode or 0
            if frontend.poll() is not None:
                kill_tree(backend.pid)
                return frontend.returncode or 0
            time.sleep(0.25)
    except KeyboardInterrupt:
        kill_tree(backend.pid)
        kill_tree(frontend.pid)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
