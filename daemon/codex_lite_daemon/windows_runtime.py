"""Transport helpers for opt-in Windows-native execution."""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path, PurePosixPath, PureWindowsPath

WINDOWS_CODEX_PROVIDER = "windows-openai"
WINDOWS_CODEX_MODEL_PREFIX = WINDOWS_CODEX_PROVIDER + ":"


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
    env = {key: os.environ[key] for key in ("WSL_INTEROP", "WSL_DISTRO_NAME") if key in os.environ}
    env.update(CODEX_HOME=windows_home, WSLENV="CODEX_HOME/w")
    return str(target), env


def windows_working_directory(project_path: str) -> str | None:
    """Map the same project directory, never a second copy or a guessed UNC path."""
    match = re.fullmatch(r"/mnt/([a-zA-Z])(?:/(.*))?", project_path)
    if not match:
        return None
    drive, tail = match.groups()
    parts = tail.split("/") if tail else []
    if any(not part or part in {".", ".."} or part.endswith((" ", "."))
           or re.search(r'[:\\<>"|?*\x00-\x1f]', part) or PureWindowsPath(part).is_reserved() for part in parts):
        return None
    return str(PureWindowsPath(f"{drive.upper()}:\\", *parts))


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
