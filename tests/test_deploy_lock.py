"""The image installs from deploy/requirements.lock, not uv.lock. A dependency added to
pyproject/uv.lock but not exported there builds an image that cannot start, which only the
release pipeline's startup probe would catch. Keep them in step here instead."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(not shutil.which("uv"), reason="needs uv")
def test_deploy_lock_matches_uv_lock(tmp_path):
    exported = tmp_path / "requirements.lock"
    subprocess.run(
        ["uv", "export", "--frozen", "--no-dev", "--no-emit-project", "--no-header",
         "--output-file", str(exported)],
        cwd=ROOT, check=True, capture_output=True,
    )
    assert exported.read_text() == (ROOT / "deploy/requirements.lock").read_text(), (
        "deploy/requirements.lock is stale: run `uv export --frozen --no-dev "
        "--no-emit-project --no-header --output-file deploy/requirements.lock`"
    )
