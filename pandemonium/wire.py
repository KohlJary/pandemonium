"""JSON lines, the only wire format: between pandemoniumd and its workers (pipes) and its clients (a Unix
socket). One object per line."""

from __future__ import annotations

import json
import os
from pathlib import Path

LIMIT = 16 * 1024 * 1024  # a line may carry a long reply


def dumps(obj: dict) -> bytes:
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode()


def loads(line: bytes):
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def runtime_dir() -> Path:
    base = os.environ.get("PANDEMONIUM_RUNTIME") or os.path.join(
        os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/pandemonium-{os.getuid()}", "pandemonium")
    return Path(base)


def socket_path() -> Path:
    return runtime_dir() / "pd.sock"


def config_dir() -> Path:
    return Path(os.environ.get("PANDEMONIUM_CONFIG") or Path.home() / ".config" / "pandemonium")


def state_dir() -> Path:
    return Path(os.environ.get("PANDEMONIUM_STATE") or Path.home() / ".local" / "state" / "pandemonium")
