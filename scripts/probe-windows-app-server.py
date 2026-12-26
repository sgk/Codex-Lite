"""Run from the WSL development checkout with an explicit Windows codex.exe."""

import argparse
import asyncio
from pathlib import Path

from codex_lite_daemon.windows_runtime import probe_windows_app_server, windows_working_directory


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("executable", type=Path)
    parser.add_argument("project", type=Path)
    args = parser.parse_args()
    project = args.project.resolve()
    working_directory = windows_working_directory(project.as_posix())
    if not project.is_dir() or working_directory is None:
        parser.error("双方から同じ実体を参照できる /mnt/<drive> 配下の作業フォルダーが必要です。")
    try:
        asyncio.run(probe_windows_app_server(args.executable))
    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
        parser.exit(1, f"Windows app-server に接続できませんでした ({type(exc).__name__})。\n")
    print(f"Windows app-server stdio handshake: OK; Windows側の作業パス候補: {working_directory}")


if __name__ == "__main__":
    main()
