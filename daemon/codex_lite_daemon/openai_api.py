import os
import stat
from pathlib import Path

from .windows_runtime import WINDOWS_CODEX_MODEL_PREFIX, WINDOWS_OPENAI_API_MODEL_PREFIX


OPENAI_API_PROVIDER = "openai-api"
OPENAI_API_MODEL_PREFIX = "openai-api:"


def read_openai_api_key() -> str | None:
    """Read the one explicitly configured WSL secret without sourcing a shell file."""
    if os.name == "nt":
        return None
    path = Path.home() / ".config/codex-lite/openai.env"
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "r", encoding="utf-8") as file:
            mode = os.fstat(file.fileno())
            if not stat.S_ISREG(mode.st_mode) or mode.st_uid != os.getuid() or mode.st_mode & 0o077:
                return None
            raw = file.read(4097)
    except (OSError, UnicodeError):
        return None
    if len(raw) > 4096:
        return None
    values = [line.removeprefix("OPENAI_API_KEY=") for line in raw.splitlines() if line.startswith("OPENAI_API_KEY=")]
    if len(values) != 1 or not 3 < len(values[0]) <= 1024:
        return None
    key = values[0]
    return key if key.startswith("sk-") and key.isascii() and all(c.isalnum() or c in "-_" for c in key) else None


def api_home(app_data_dir: Path) -> Path:
    return app_data_dir / "openai-api-codex-home"


def codex_model(model: str) -> str:
    for prefix in (WINDOWS_CODEX_MODEL_PREFIX, WINDOWS_OPENAI_API_MODEL_PREFIX):
        if model.startswith(prefix):
            return model.removeprefix(prefix)
    return model.removeprefix(OPENAI_API_MODEL_PREFIX)
