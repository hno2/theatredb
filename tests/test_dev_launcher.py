from pathlib import Path
from unittest.mock import Mock

import pytest
from watchfiles import PythonFilter

from frontend import dev


def test_env_file_enables_process_reload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("THEATERDB_ENV=development\n")
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("THEATERDB_ENV", raising=False)
    monkeypatch.setattr(dev.sys, "argv", ["dev", "--server.port=8502"])
    watch = Mock()
    monkeypatch.setattr("watchfiles.run_process", watch)

    dev.main()

    watch.assert_called_once()
    args, kwargs = watch.call_args
    assert args == (tmp_path / "backend", tmp_path / "frontend")
    assert kwargs["target"] is dev._run_streamlit
    assert kwargs["args"] == (("--server.address=127.0.0.1", "--server.port=8502", "--server.fileWatcherType=none"),)
    assert isinstance(kwargs["watch_filter"], PythonFilter)


def test_environment_overrides_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("THEATERDB_ENV=development\n")
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("THEATERDB_ENV", "production")
    monkeypatch.setattr(dev.sys, "argv", ["dev", "--server.port=8502"])
    execute = Mock()
    monkeypatch.setattr(dev.os, "execv", execute)

    dev.main()

    execute.assert_called_once_with(
        dev.sys.executable,
        (dev.sys.executable, "-m", "streamlit", "run", str(tmp_path / "frontend/app.py"), "--server.port=8502"),
    )


@pytest.mark.parametrize("environment", [None, "production", "staging"])
def test_non_development_does_not_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environment: str | None
) -> None:
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("THEATERDB_DEV_RELOAD", "1")
    if environment is None:
        monkeypatch.delenv("THEATERDB_ENV", raising=False)
    else:
        monkeypatch.setenv("THEATERDB_ENV", environment)
    monkeypatch.setattr(dev.sys, "argv", ["dev"])
    execute = Mock()
    monkeypatch.setattr(dev.os, "execv", execute)
    watch = Mock()
    monkeypatch.setattr("watchfiles.run_process", watch)

    dev.main()

    execute.assert_called_once()
    watch.assert_not_called()
