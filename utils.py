"""Shared helpers: logging, env access, subprocess wrappers, paths."""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCRIPTS_DIR = ROOT / "scripts"
OUTPUT_DIR = ROOT / "output"
WORK_DIR = ROOT / "work"
STORIES_CSV = ROOT / "stories.csv"

try:  # optional locally, not needed in GitHub Actions
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except ImportError:  # pragma: no cover
    pass

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


log = get_logger("utils")


class PipelineError(RuntimeError):
    """Raised for any unrecoverable pipeline failure."""


def env(name: str, default: str | None = None, required: bool = False) -> str | None:
    value = os.getenv(name)
    if value is not None:
        value = value.strip()
    if not value:
        value = default
    if required and not value:
        raise PipelineError(f"Missing required environment variable: {name}")
    return value


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def ensure_dirs() -> None:
    for d in (SCRIPTS_DIR, OUTPUT_DIR, WORK_DIR):
        d.mkdir(parents=True, exist_ok=True)


def require_binary(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise PipelineError(f"'{name}' not found on PATH. Install FFmpeg first.")
    return path


def run(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    """Run a command, raising PipelineError with stderr tail on failure."""
    log.debug("RUN %s", " ".join(str(c) for c in cmd))
    proc = subprocess.run(
        [str(c) for c in cmd],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        tail = "\n".join(proc.stderr.strip().splitlines()[-25:])
        raise PipelineError(f"Command failed ({proc.returncode}): {cmd[0]} ...\n{tail}")
    return proc


def probe_duration(path: Path) -> float:
    """Exact media duration in seconds via ffprobe."""
    proc = run(
        [
            require_binary("ffprobe"),
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "json",
            str(path),
        ]
    )
    data = json.loads(proc.stdout or "{}")
    try:
        return float(data["format"]["duration"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PipelineError(f"Could not read duration of {path}") from exc


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))
