"""Meeting transcriber. The version is set only in pyproject.toml (see CHANGELOG.md)."""
import tomllib
from pathlib import Path


def _version() -> str:
    try:
        with (Path(__file__).resolve().parent.parent / "pyproject.toml").open("rb") as f:
            return tomllib.load(f)["project"]["version"]
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        try:
            from importlib.metadata import version
            return version("meeting-transcriber")
        except Exception:
            return "unknown"


__version__ = _version()
