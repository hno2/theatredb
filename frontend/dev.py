"""Local Streamlit launcher with development-mode whole-process reload."""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]


def _run_streamlit(arguments: tuple[str, ...]) -> None:
    os.execv(  # ruff: ignore[start-process-with-no-shell] - Launch the current interpreter without a shell.
        sys.executable, (sys.executable, "-m", "streamlit", "run", str(ROOT / "frontend/app.py"), *arguments)
    )


def main() -> None:
    """Launch Streamlit with process reload in development mode."""
    load_dotenv(ROOT / ".env", override=False)
    os.chdir(ROOT)
    arguments = tuple(sys.argv[1:])
    if os.getenv("THEATERDB_ENV") == "development":
        from watchfiles import PythonFilter, run_process  # ruff: ignore[import-outside-top-level]

        run_process(
            ROOT / "backend",
            ROOT / "frontend",
            target=_run_streamlit,
            args=(("--server.address=127.0.0.1", *arguments, "--server.fileWatcherType=none"),),
            watch_filter=PythonFilter(),
        )
    else:
        _run_streamlit(arguments)


if __name__ == "__main__":
    main()
