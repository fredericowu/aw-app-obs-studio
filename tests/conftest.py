import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "commands"))


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _private_workspace_home(tmp_path, monkeypatch):
    """The registry lives under AW_WORKSPACE_HOME/data; never touch the real one."""
    monkeypatch.setenv("AW_WORKSPACE_HOME", str(tmp_path / "aw-home"))
