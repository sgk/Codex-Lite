"""One database owner, with stdin-lifetime leases for desktop clients."""
from __future__ import annotations

import errno
import json
import logging
import os
import secrets
import socket
import stat
import tempfile
import threading
import time
from typing import Callable, TextIO

from .config import Config

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class DaemonInstance:
    STARTUP_TIMEOUT = 180.0

    def __init__(self, config: Config) -> None:
        self.config = config
        self.path = config.app_data_dir / ("daemon-control.json" if os.name == "nt" else "daemon-control.sock")
        self.endpoint_path = config.app_data_dir / "daemon-endpoint.json"
        self._lock = None
        self._listener: socket.socket | None = None
        self._guard = threading.Lock()
        self._closed = threading.Event()
        self._clients = 1  # The owner's stdin is the first client lease.
        self._closing = False
        self._stop: Callable[[], None] = lambda: None
        self._ready: dict = {}
        self._owns_socket = False
        self._control_token: str | None = None
        self._last_attached_client: threading.Thread | None = None

    def acquire(self) -> bool:
        # Lock beside the DB, not the executable: every deployment must share it.
        self.config.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.config.app_data_dir.mkdir(parents=True, exist_ok=True)
        database_path = self.config.database_path.resolve()
        self._lock = (database_path.parent / (database_path.name + ".daemon.lock")).open("a+b")
        os.chmod(self._lock.name, 0o600)
        try:
            if os.name == "nt":
                self._lock.seek(0)
                msvcrt.locking(self._lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(self._lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._lock.close()
            self._lock = None
            if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise
            return False
        # Pre-lock versions must be stopped explicitly; never overwrite their endpoint.
        if os.name != "nt" and self.endpoint_path.exists():
            endpoint = json.loads(self.endpoint_path.read_text(encoding="utf-8"))
            pid = endpoint.get("pid")
            if not isinstance(pid, int) or pid <= 0:
                raise RuntimeError("既存デーモンの接続先に有効なPIDがありません。起動を停止しました。")
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                pass
            else:
                raise RuntimeError(f"旧方式のデーモン PID {pid} が残っています。既存のCodex Liteをすべて正常終了してから起動してください。")
        return True

    def _identity(self) -> dict:
        return {
            "databasePath": str(self.config.database_path.resolve()),
            "codexHome": str(self.config.codex_home.resolve()),
            "runnerMode": self.config.runner_mode,
        }

    def serve_clients(self, ready: dict, stop: Callable[[], None]) -> None:
        self._ready = ready
        self._stop = stop
        if os.name == "nt":
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.bind(("127.0.0.1", 0))
            self._control_token = secrets.token_urlsafe(32)
        else:
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            if self.path.exists():
                if not stat.S_ISSOCK(self.path.lstat().st_mode):
                    listener.close()
                    raise RuntimeError(f"デーモン制御ソケットの場所に別のファイルがあります: {self.path}")
                self.path.unlink()
            listener.bind(str(self.path))
            os.chmod(self.path, 0o600)
        listener.listen(16)
        listener.settimeout(0.2)
        self._listener = listener
        if self._control_token is not None:
            # The Windows state directory is per-user. Publish the loopback
            # control port and its secret atomically without logging either.
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as output:
                temporary = output.name
                json.dump({"port": listener.getsockname()[1], "token": self._control_token}, output)
            try:
                os.replace(temporary, self.path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        self._owns_socket = True
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        listener = self._listener
        assert listener is not None
        while True:
            try:
                connection, _ = listener.accept()
            except socket.timeout:
                with self._guard:
                    if self._closing:
                        return
                continue
            except OSError:
                return
            threading.Thread(target=self._client, args=(connection,), daemon=True).start()

    def _client(self, connection: socket.socket) -> None:
        attached = False
        try:
            connection.settimeout(10)
            with connection, connection.makefile("rwb") as stream:
                request = json.loads(stream.readline(8192))
                with self._guard:
                    expected = self._control_token
                    supplied = request.pop("token", None) if isinstance(request, dict) and expected is not None else None
                    if expected is not None and (not isinstance(supplied, str) or not supplied.isascii() or not secrets.compare_digest(supplied, expected)):
                        response = {"error": "デーモンの制御接続を認証できませんでした。"}
                    elif self._closing:
                        response = {"error": "既存デーモンは終了処理中です。終了後に起動してください。"}
                    elif request != self._identity():
                        response = {"error": "既存デーモンとDB・Codex HOME・実行モードが異なります。共有接続を停止しました。"}
                    else:
                        self._clients += 1
                        attached = True
                        response = self._ready
                stream.write((json.dumps(response) + "\n").encode())
                stream.flush()
                connection.settimeout(None)
                if attached:
                    while stream.read(1):
                        pass
                    attached = False
                    if self.release_client(waiting_for_close=True):
                        # Hold the write side open until the final lease's
                        # shutdown has cleaned up the endpoint and owner lock.
                        self._closed.wait()
                    connection.shutdown(socket.SHUT_WR)
        except (OSError, ValueError) as exc:
            # Do not log request contents; retain the type and OS error for diagnosis.
            logging.getLogger(__name__).warning("daemon control connection failed: %s: %s", type(exc).__name__, exc)
        finally:
            connection.close()
            if attached:
                self.release_client()

    def release_client(self, *, waiting_for_close: bool = False) -> bool:
        """Release one lease and report whether it was the last."""
        with self._guard:
            self._clients -= 1
            if self._clients == 0:
                self._closing = True
                if waiting_for_close:
                    self._last_attached_client = threading.current_thread()
                self._stop()
                return True
            return False

    def attach(self, stdin: TextIO, stdout: TextIO) -> bool:
        # A closing owner can disappear during the handshake. Re-enter the
        # same lock/attach protocol; only an acquired lock permits becoming owner.
        # Bad metadata and identity mismatches remain hard failures.
        deadline = time.monotonic() + self.STARTUP_TIMEOUT
        closing_message = "既存デーモンは終了処理中です。終了後に起動してください。"
        while True:
            attached = False
            try:
                identity = self._identity()
                if os.name == "nt":
                    control = json.loads(self.path.read_text(encoding="utf-8"))
                    port, token = control.get("port"), control.get("token")
                    if not isinstance(port, int) or not 1 <= port <= 65535 or not isinstance(token, str) or not token:
                        raise RuntimeError("Windowsデーモンの制御接続情報が不正です。")
                    identity["token"] = token
                    family, address = socket.AF_INET, ("127.0.0.1", port)
                else:
                    family, address = socket.AF_UNIX, str(self.path)
                with socket.socket(family, socket.SOCK_STREAM) as connection:
                    connection.settimeout(min(10, max(0.01, deadline - time.monotonic())))
                    connection.connect(address)
                    with connection.makefile("rwb") as stream:
                        stream.write((json.dumps(identity) + "\n").encode())
                        stream.flush()
                        line = stream.readline(8192)
                        if not line:
                            raise ConnectionResetError("既存デーモンが応答前に接続を閉じました。")
                        ready = json.loads(line)
                        if ready.get("error") == closing_message:
                            raise ConnectionResetError(closing_message)
                        if "error" in ready:
                            raise RuntimeError(ready["error"])
                        if ready.get("event") != "ready" or ready.get("host") != "127.0.0.1" or not isinstance(ready.get("port"), int):
                            raise RuntimeError("既存デーモンの接続情報が不正です。")
                        attached = True
                        print(json.dumps(ready), file=stdout, flush=True)
                        for _ in stdin:
                            pass
                        connection.shutdown(socket.SHUT_WR)
                        connection.settimeout(None)
                        # The owner closes this connection after releasing our
                        # lease, or after shutdown if it was the last one.
                        stream.read(1)
                        return True
            except OSError as exc:
                if attached:
                    raise
                if exc.errno not in {errno.ENOENT, errno.ECONNREFUSED, errno.ECONNRESET, errno.EPIPE} and getattr(exc, "winerror", None) not in {2, 10061, 10054} and not isinstance(exc, ConnectionResetError):
                    raise
                if time.monotonic() >= deadline:
                    raise RuntimeError("既存デーモンの終了または接続を待機中にタイムアウトしました。二重起動は行いません。") from exc
                if self.acquire():
                    return False
                time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))

    def close(self) -> None:
        with self._guard:
            self._closing = True
        if self._listener is not None:
            self._listener.close()
            self._listener = None
        if self._owns_socket:
            self.path.unlink(missing_ok=True)
            self._owns_socket = False
        if self._lock is not None:
            self._lock.close()
            self._lock = None
        self._closed.set()
        # Let the last attached client finish the TCP half-close before the
        # owner process goes away; otherwise Windows can send a reset.
        if self._last_attached_client is not None and self._last_attached_client is not threading.current_thread():
            self._last_attached_client.join(timeout=2)
