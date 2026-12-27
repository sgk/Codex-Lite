"""Transport helpers for opt-in Windows-native execution."""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path, PureWindowsPath

from .errors import AppError

WINDOWS_CODEX_PROVIDER = "windows-openai"
WINDOWS_CODEX_MODEL_PREFIX = WINDOWS_CODEX_PROVIDER + ":"
WINDOWS_OPENAI_API_PROVIDER = "windows-openai-api"
WINDOWS_OPENAI_API_MODEL_PREFIX = WINDOWS_OPENAI_API_PROVIDER + ":"
WINDOWS_PROVIDERS = frozenset({WINDOWS_CODEX_PROVIDER, WINDOWS_OPENAI_API_PROVIDER})


def native_runtime_paths(provider: str = WINDOWS_CODEX_PROVIDER) -> tuple[str, str]:
    if config_path := os.environ.get("CODEX_LITE_WINDOWS_RUNTIME_CONFIG"):
        options = json.loads(Path(config_path).read_text(encoding="utf-8"))
        home_key = "openAiApiHome" if provider == WINDOWS_OPENAI_API_PROVIDER else "codexHome"
        if not isinstance(options, dict) or not all(isinstance(options.get(key), str) and options[key] for key in ("executable", home_key)):
            raise ValueError("Expected executable and codexHome paths.")
        if provider == WINDOWS_OPENAI_API_PROVIDER:
            subscription = options.get("codexHome")
            if isinstance(subscription, str) and subscription:
                api_home = Path(options[home_key]).resolve()
                subscription_home = Path(subscription).resolve()
                api_windows = PureWindowsPath(windows_working_directory(str(api_home)) or ".")
                subscription_windows = PureWindowsPath(windows_working_directory(str(subscription_home)) or ".")
                if api_windows.is_relative_to(subscription_windows) or subscription_windows.is_relative_to(api_windows):
                    raise ValueError("The Windows API and subscription homes must be separate.")
        return options["executable"], options[home_key]
    if provider == WINDOWS_OPENAI_API_PROVIDER:
        raise ValueError("Configure openAiApiHome in windows-runtime.json.")
    return os.environ["CODEX_LITE_WINDOWS_CODEX"], os.environ["CODEX_LITE_WINDOWS_CODEX_HOME"]


def windows_model_for_choice(model: str) -> str:
    return model if model.startswith(WINDOWS_OPENAI_API_MODEL_PREFIX) else WINDOWS_CODEX_MODEL_PREFIX + model


def native_app_server_launch(executable: str, home: str) -> tuple[str, dict[str, str]]:
    if not Path(executable).is_absolute() or not Path(home).is_absolute():
        raise ValueError("Windowsドライブ上のWSL絶対パスを指定してください。")
    target = Path(executable).resolve(strict=True)
    directory = Path(home).resolve(strict=True)
    windows_home = windows_working_directory(directory.as_posix())
    if not target.is_file() or target.suffix.lower() != ".exe" or windows_working_directory(target.as_posix()) is None:
        raise ValueError("Windowsドライブ上の codex.exe を明示指定してください。")
    if not directory.is_dir() or not windows_home:
        raise ValueError("Windowsドライブ上に専用のCodexホームを用意してください。")
    if os.name == "nt":
        env = {key: os.environ[key] for key in (
            "SystemRoot", "WINDIR", "PATH", "TEMP", "TMP", "USERPROFILE",
            "LOCALAPPDATA", "APPDATA", "COMSPEC", "PATHEXT", "ProgramFiles", "ProgramData",
        ) if key in os.environ}
        env["CODEX_HOME"] = windows_home
        return str(target), env
    env = {key: os.environ[key] for key in ("WSL_INTEROP", "WSL_DISTRO_NAME") if key in os.environ}
    env.update(CODEX_HOME=windows_home, WSLENV="CODEX_HOME/w")
    return str(target), env


def windows_history_home(provider: str = WINDOWS_CODEX_PROVIDER) -> Path | None:
    try:
        _, configured = native_runtime_paths(provider)
        home = Path(configured)
        if home.is_absolute():
            home = home.resolve(strict=True)
            if home.is_dir() and windows_working_directory(str(home)) is not None:
                return home
    except (OSError, KeyError, ValueError):
        pass
    return None


def _invalid_windows_component(part: str) -> bool:
    return (not part or part in {".", ".."} or part.endswith((" ", "."))
            or bool(re.search(r'[:\\<>"|?*\x00-\x1f]', part)) or PureWindowsPath(part).is_reserved())


def windows_working_directory(project_path: str, distro_name: str = "") -> str | None:
    """Map a project to the same directory on a Windows drive or the named WSL share."""
    if os.name == "nt":
        path = PureWindowsPath(project_path)
        if not re.fullmatch(r"[a-zA-Z]:", path.drive) or not path.is_absolute() or any(_invalid_windows_component(part) for part in path.parts[1:]):
            return None
        return str(path)
    match = re.fullmatch(r"/mnt/([a-zA-Z])(?:/(.*))?", project_path)
    if match:
        drive, tail = match.groups()
        root = f"{drive.upper()}:\\"
    elif project_path.startswith("/") and "/" not in distro_name and not _invalid_windows_component(distro_name):
        tail = project_path[1:]
        root = f"\\\\wsl.localhost\\{distro_name}\\"
    else:
        return None
    parts = tail.split("/") if tail else []
    if any(_invalid_windows_component(part) for part in parts):
        return None
    return str(PureWindowsPath(root, *parts))


def require_windows_working_directory(project_path: str, distro_name: str) -> str:
    path = windows_working_directory(project_path, distro_name)
    if path is None:
        raise AppError("windows_workspace_unsupported", "作業フォルダーのパスをWindows形式に変換できません。WSLのディストリビューション名とフォルダー名を確認してください。", 422)
    return path


def windows_path_to_wsl(value: str, distro_name: str = "") -> str | None:
    """Translate only local drives and the current distro, never other UNC shares."""
    normalized = value.replace("\\", "/")
    lowered = normalized.casefold()
    if lowered.startswith("//?/unc/"):
        normalized = "//" + normalized[8:]
    elif lowered.startswith("//?/"):
        normalized = normalized[4:]
    if os.name == "nt":
        return windows_working_directory(normalized)
    lowered = normalized.casefold()
    for prefix in ("//wsl.localhost/", "//wsl$/"):
        if lowered.startswith(prefix):
            distro, _, tail = normalized[len(prefix):].partition("/")
            return "/" + tail if distro_name and distro.casefold() == distro_name.casefold() else None
    drive = re.fullmatch(r"([a-zA-Z]):/(.*)", normalized)
    if drive:
        letter, tail = drive.groups()
        return f"/mnt/{letter.lower()}/{tail}"
    return None


def default_execution_environment(project_path: str) -> str:
    return "windows" if windows_working_directory(project_path) is not None else "wsl"


async def probe_windows_app_server(executable: Path, *, timeout: float = 10) -> None:
    """Check the stdio handshake on an explicitly installed Windows executable."""
    target = executable.resolve(strict=True)
    if not target.is_file() or target.suffix.lower() != ".exe" or windows_working_directory(target.as_posix()) is None:
        raise ValueError("Windowsドライブ上の codex.exe を明示指定してください。")
    child = await asyncio.create_subprocess_exec(
        str(target), "app-server", "--listen", "stdio://",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        # Don't export WSL's Codex homes, credentials, or WSLENV into the Windows process.
        env={key: os.environ[key] for key in ("WSL_INTEROP", "WSL_DISTRO_NAME") if key in os.environ},
        limit=256 * 1024,
    )
    assert child.stdin is not None and child.stdout is not None
    try:
        async with asyncio.timeout(timeout):
            initialize = {"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "codex_lite_windows_probe", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            }}
            child.stdin.write(json.dumps(initialize).encode() + b"\n")
            await child.stdin.drain()
            while line := await child.stdout.readline():
                message = json.loads(line)
                if not isinstance(message, dict) or message.get("id") != 1:
                    continue
                result = message.get("result")
                if not isinstance(result, dict) or not isinstance(result.get("userAgent"), str):
                    raise RuntimeError("Windows app-server の初期化に失敗しました。")
                child.stdin.write(b'{"method":"initialized"}\n')
                await child.stdin.drain()
                return
            raise RuntimeError("Windows app-server が初期化前に終了しました。")
    finally:
        child.stdin.close()
        try:
            await asyncio.wait_for(child.wait(), timeout=3)
        except TimeoutError:
            child.kill()
            await child.wait()
