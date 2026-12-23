import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def contents(folder):
    return {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("script", [
    "replication_benchmark/run_generation.py",
    "replication_benchmark/run_burnout_corrected.py",
    "replication_benchmark/run_burnout_stability.py",
    "expert_rating/prepare_blinded.py",
])
def test_study_script_stops_while_saved_data_exists(script, tmp_path):
    tracked = subprocess.check_output(["git", "ls-files", "research"], cwd=REPO, text=True)
    for name in tracked.splitlines():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / name, tmp_path / name)
    before = contents(tmp_path)
    env = {k: v for k, v in os.environ.items() if "KEY" not in k}
    env |= {"APP_MODE": "mock", "SEARCH_PROVIDER": "local", "PYTHONPATH": str(REPO)}
    run = subprocess.run([sys.executable, tmp_path / "research" / script], cwd=tmp_path, env=env,
                         stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    assert run.returncode != 0
    assert "before a new run." in run.stderr
    assert contents(tmp_path) == before
