from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any

from .config import Config
from .deepseek import DEEPSEEK_PROVIDER, ensure_model_catalog
from .errors import AppError
from .openai_api import OPENAI_API_PROVIDER, api_home, read_openai_api_key
from .opencode import OPENCODE_PROVIDER, OpenCodeClient
from .process_env import codex_process_env
from .windows_runtime import WINDOWS_CODEX_PROVIDER, WINDOWS_OPENAI_API_PROVIDER, WINDOWS_PROVIDERS, native_app_server_launch, native_runtime_paths, require_windows_working_directory
from .runner.codex_runner import CodexRunner


SERVER_REQUEST_ID_KEY = "serverRequestId"


@dataclass
class AppServerNotification:
    method: str
    params: dict[str, Any]


class AppServerClient:
    REQUEST_TIMEOUT_SECONDS = 20
    STDIO_LIMIT_BYTES = 64 * 1024 * 1024
    IDLE_SHUTDOWN_SECONDS = 15 * 60
    IDLE_RECHECK_SECONDS = 30
    THREAD_RELEASE_TIMEOUT_SECONDS = 2

    def __init__(self, config: Config, codex_runner: CodexRunner, model_provider: str | None = None) -> None:
        self.config = config
        self.codex_runner = codex_runner
        self.provider = _normalize_provider(model_provider) if model_provider is not None else None
        self._process: asyncio.subprocess.Process | None = None
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._subscribers: dict[asyncio.Queue[AppServerNotification], tuple[str, str | None] | None] = {}
        self._stderr_tail: list[str] = []
        self._last_env: dict[str, str] = {}
        self._desired_model_provider = self.provider or "openai"
        self._active_model_provider: str | None = None
        self._start_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._active_run_count = 0
        self._idle_shutdown_task: asyncio.Task | None = None
        self._requests_in_flight = 0
        self.lifecycle_error: str | None = None
        self._unsubscribed_threads: set[str] = set()
        self._api_key: str | None = None

    @property
    def is_running(self) -> bool:
        return (
            self._process is not None
            and self._process.returncode is None
            and self._reader_task is not None
            and not self._reader_task.done()
        )

    @property
    def stderr_tail(self) -> list[str]:
        return list(self._stderr_tail[-40:])

    async def request(self, method: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        self._requests_in_flight += 1
        try:
            await self.ensure_started()
            return await asyncio.wait_for(self._request_subscribed(method, params), timeout=timeout or self.REQUEST_TIMEOUT_SECONDS)
        except asyncio.TimeoutError as exc:
            raise AppError("app_server_timeout", f"Codex app-server request timed out: {method}", 504) from exc
        finally:
            self._requests_in_flight -= 1
            self._schedule_idle_shutdown()

    async def request_if_running(self, method: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        """Send a diagnostic request without starting or replacing app-server."""
        if not self.is_running:
            raise AppError("app_server_not_running", "Codex app-server is not running.", 503)
        self._requests_in_flight += 1
        try:
            return await asyncio.wait_for(self._request_started(method, params), timeout=timeout or self.REQUEST_TIMEOUT_SECONDS)
        except asyncio.TimeoutError as exc:
            raise AppError("app_server_timeout", f"Codex app-server request timed out: {method}", 504) from exc
        finally:
            self._requests_in_flight -= 1
            self._schedule_idle_shutdown()

    async def _request_subscribed(self, method: str, params: dict[str, Any] | None) -> dict[str, Any]:
        thread_id = (params or {}).get("threadId")
        if method == "turn/start" and thread_id in self._unsubscribed_threads:
            # An unloaded thread and an unsubscribed-but-still-loaded thread
            # are different. Rejoin explicitly before expecting notifications.
            await self._request_started("thread/resume", {"threadId": thread_id, "excludeTurns": True})
            self._unsubscribed_threads.discard(thread_id)
        response = await self._request_started(method, params)
        if method == "thread/resume":
            self._unsubscribed_threads.discard(thread_id)
        return response

    async def _request_started(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self.provider in WINDOWS_PROVIDERS and params is not None and "cwd" in params:
            path = require_windows_working_directory(str(params["cwd"]), self.config.wsl_distro_name)
            params = params | {"cwd": path}
        assert self._process is not None
        assert self._process.stdin is not None
        request_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[request_id] = future
        try:
            await self._write({"id": request_id, "method": method, "params": params or {}})
            return await future
        finally:
            self._pending.pop(request_id, None)

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self._requests_in_flight += 1
        try:
            await self.ensure_started()
            await self._write({"method": method, "params": params or {}})
        finally:
            self._requests_in_flight -= 1
            self._schedule_idle_shutdown()

    async def respond_server_request(self, request_id: int | str, result: dict[str, Any]) -> None:
        await self._write({"id": request_id, "result": result})

    async def reject_server_request(self, request_id: int | str, message: str) -> None:
        await self._write(
            {
                "id": request_id,
                "error": {"code": -32601, "message": message},
            }
        )

    async def subscribe(self) -> AsyncIterator[AppServerNotification]:
        queue = self.subscribe_queue()
        try:
            while True:
                yield await queue.get()
        finally:
            self.unsubscribe_queue(queue)

    def subscribe_queue(self, thread_id: str | None = None, turn_id: str | None = None) -> asyncio.Queue[AppServerNotification]:
        queue: asyncio.Queue[AppServerNotification] = asyncio.Queue()
        self._subscribers[queue] = (thread_id, turn_id) if thread_id is not None else None
        return queue

    def bind_queue(self, queue: asyncio.Queue[AppServerNotification], thread_id: str, turn_id: str | None = None) -> None:
        if queue not in self._subscribers:
            raise RuntimeError("app-server notification queue is not subscribed")
        self._subscribers[queue] = (thread_id, turn_id)

    def unsubscribe_queue(self, queue: asyncio.Queue[AppServerNotification]) -> None:
        self._subscribers.pop(queue, None)
        while not queue.empty():
            queue.get_nowait()

    async def release_thread_if_unused(self, thread_id: str) -> bool:
        """Caller serializes this with turn start. Unsubscribe is not a kill."""
        if not self.is_running or any(route and route[0] == thread_id for route in self._subscribers.values()):
            return False
        try:
            async with asyncio.timeout(self.THREAD_RELEASE_TIMEOUT_SECONDS):
                if not await self._thread_is_idle(thread_id):
                    return False
                # Once sent, an RPC can take effect even if its reply times
                # out. The next turn must rejoin in either outcome.
                self._unsubscribed_threads.add(thread_id)
                response = await self.request_if_running("thread/unsubscribe", {"threadId": thread_id})
                if response.get("status") not in {"unsubscribed", "notSubscribed", "notLoaded"}:
                    raise RuntimeError(f"Unexpected thread/unsubscribe status: {response.get('status')}")
            self.lifecycle_error = None
            return True
        except Exception as exc:
            self.lifecycle_error = f"thread release: {type(exc).__name__}: {exc}"
            return False

    async def _thread_is_idle(self, thread_id: str) -> bool:
        response = await self.request_if_running("thread/read", {"threadId": thread_id, "includeTurns": False})
        status = response.get("thread", {}).get("status", {})
        if status.get("type") == "notLoaded":
            return True
        if status.get("type") != "idle":
            return False
        terminals = await self.request_if_running("thread/backgroundTerminals/list", {"threadId": thread_id, "limit": 1})
        if not isinstance(terminals.get("data"), list):
            raise RuntimeError("thread/backgroundTerminals/list did not return data")
        return not terminals["data"] and not terminals.get("nextCursor")

    async def _can_close_idle(self) -> bool:
        if self._active_run_count or self._requests_in_flight or self._pending:
            return False
        cursor = None
        while True:
            response = await self.request_if_running("thread/loaded/list", {"limit": 100, "cursor": cursor})
            threads = response.get("data")
            if not isinstance(threads, list) or not all(isinstance(item, str) for item in threads):
                raise RuntimeError("thread/loaded/list did not return thread IDs")
            for thread_id in threads:
                if not await self._thread_is_idle(thread_id):
                    return False
            next_cursor = response.get("nextCursor")
            if not next_cursor:
                break
            if next_cursor == cursor:
                raise RuntimeError("thread/loaded/list repeated its cursor")
            cursor = next_cursor
        return not self._active_run_count and not self._requests_in_flight and not self._pending

    async def _dispatch_notification(self, notification: AppServerNotification) -> None:
        if notification.method == "thread/closed":
            self._unsubscribed_threads.discard(notification.params.get("threadId"))
        for queue, route in list(self._subscribers.items()):
            if route is None or notification.method == "app_server/exited" or _notification_matches_route(notification, route):
                await queue.put(notification)

    async def ensure_started(self) -> None:
        if os.name == "nt" and self.provider not in WINDOWS_PROVIDERS:
            raise AppError("windows_only_runtime", "Windows単体構成ではWSLの実行環境を起動できません。", 409)
        if self.is_running and self._active_model_provider == self._desired_model_provider:
            return
        async with self._start_lock:
            if self.is_running and self._active_model_provider == self._desired_model_provider:
                return
            # A process can remain alive after its stdout reader has failed.
            # Retire that half-alive transport before replacing it.
            if self._process is not None:
                await self.close()
            if self.provider == OPENAI_API_PROVIDER:
                self._api_key = read_openai_api_key()
                if not self._api_key:
                    raise AppError("openai_api_key_missing", "WSLの ~/.config/codex-lite/openai.env にOpenAI APIキーを設定してください。", 409)
            if self.provider in WINDOWS_PROVIDERS:
                codex, env = self.validate_native_launch()
            else:
                codex = await self.codex_runner.resolve()
                self._prepare_codex_home()
                env = self._env()
            self._last_env = dict(env)
            self._process = await asyncio.create_subprocess_exec(
                *self._command_args(codex, self._desired_model_provider),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                limit=self.STDIO_LIMIT_BYTES,
            )
            self._reader_task = asyncio.create_task(self._read_stdout())
            self._stderr_task = asyncio.create_task(self._read_stderr())
            try:
                response = await asyncio.wait_for(
                    self._request_started(
                        "initialize",
                        {
                            "clientInfo": {
                                "name": "codex_lite",
                                "title": "Codex Lite",
                                "version": "0.1.0",
                            },
                            "capabilities": {"experimentalApi": True},
                        },
                    ),
                    timeout=self.REQUEST_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError as exc:
                raise AppError("app_server_timeout", "Codex app-server initialize timed out.", 504) from exc
            if "userAgent" not in response:
                raise AppError("app_server_initialize_failed", "Codex app-server did not initialize.", 503)
            if self.provider in WINDOWS_PROVIDERS:
                home = response.get("codexHome")
                if not isinstance(home, str) or PureWindowsPath(home) != PureWindowsPath(env["CODEX_HOME"]):
                    await self.close()
                    raise AppError("windows_codex_home_mismatch", "Windows版Codexが指定された専用ホームを使用していません。", 503)
            await self._write({"method": "initialized"})
            if self.provider in WINDOWS_PROVIDERS:
                try:
                    account = await asyncio.wait_for(
                        self._request_started("account/read", {"refreshToken": False}),
                        timeout=self.REQUEST_TIMEOUT_SECONDS,
                    )
                    identity = account.get("account")
                    expected = "apiKey" if self.provider == WINDOWS_OPENAI_API_PROVIDER else "chatgpt"
                    if not isinstance(identity, dict) or identity.get("type") != expected:
                        if expected == "apiKey":
                            raise AppError("windows_openai_api_login_required", "Windows版CodexのOpenAI API専用ホームにAPI認証を設定してください。", 409)
                        raise AppError("windows_codex_login_required", "Windows版Codexの専用ホームでChatGPTにログインしてください。", 409)
                except (AppError, OSError, TimeoutError):
                    await self.close()
                    raise
            if self.provider == OPENAI_API_PROVIDER:
                try:
                    login = await asyncio.wait_for(self._request_started("account/login/start", {
                        "type": "apiKey", "apiKey": self._api_key,
                    }), timeout=self.REQUEST_TIMEOUT_SECONDS)
                    if login.get("type") != "apiKey":
                        raise ValueError("unexpected login mode")
                    account = await asyncio.wait_for(self._request_started("account/read", {"refreshToken": False}),
                                                     timeout=self.REQUEST_TIMEOUT_SECONDS)
                    identity = account.get("account")
                    if not isinstance(identity, dict) or identity.get("type") != "apiKey":
                        raise ValueError("unexpected account mode")
                except (AppError, OSError, ValueError, TimeoutError):
                    await self.close()
                    raise AppError("openai_api_login_failed", "OpenAI APIキーで認証できませんでした。サブスクには切り替えません。", 503) from None
            self._active_model_provider = self._desired_model_provider

    def validate_native_launch(self) -> tuple[str, dict[str, str]]:
        try:
            return native_app_server_launch(*native_runtime_paths(self.provider or WINDOWS_CODEX_PROVIDER))
        except (OSError, KeyError, ValueError) as exc:
            if self.provider == WINDOWS_OPENAI_API_PROVIDER:
                raise AppError("windows_runtime_unavailable", "windows-runtime.json の openAiApiHome に、サブスクと分離した専用ホームを設定してください。", 409) from exc
            raise AppError("windows_runtime_unavailable", "windows-runtime.json にWindows版Codexの実行ファイルと専用ホームを設定してください。", 409) from exc

    async def prepare(self) -> None:
        """Start and initialize app-server, then retain the normal idle lifecycle."""
        try:
            await self.ensure_started()
        finally:
            self._schedule_idle_shutdown()

    def _prepare_codex_home(self) -> None:
        """Create the provider's Codex homes before launching app-server.

        Codex validates CODEX_HOME during startup and exits if it does not
        exist.  DeepSeek uses a private home that is intentionally created on
        first use rather than during daemon startup. Its global instructions
        are links to the primary Codex home so both providers follow the same
        user guidance without copying it.
        """
        home = self.config.deepseek_codex_home if self.provider == DEEPSEEK_PROVIDER else self.config.codex_home
        sqlite_home = self.config.deepseek_codex_sqlite_home if self.provider == DEEPSEEK_PROVIDER else self.config.codex_sqlite_home
        if self.provider == OPENAI_API_PROVIDER:
            home = api_home(self.config.app_data_dir)
            sqlite_home = home / "sqlite"
        if home is not None:
            home.mkdir(parents=True, exist_ok=True)
            if self.provider in {DEEPSEEK_PROVIDER, OPENAI_API_PROVIDER}:
                _link_global_agents_files(self.config.codex_home, home)
        if sqlite_home is not None:
            sqlite_home.mkdir(parents=True, exist_ok=True)

    def set_model_provider(self, provider: str) -> None:
        if self.provider is not None:
            return
        self._desired_model_provider = provider if provider == DEEPSEEK_PROVIDER else "openai"

    def acquire_run(self) -> None:
        self._active_run_count += 1
        self._cancel_idle_shutdown()

    async def release_run(self) -> None:
        self._active_run_count = max(0, self._active_run_count - 1)
        self._schedule_idle_shutdown()

    async def close(self) -> None:
        idle_task = self._idle_shutdown_task
        self._idle_shutdown_task = None
        if idle_task is not None and idle_task is not asyncio.current_task():
            idle_task.cancel()
        process = self._process
        self._process = None
        self._active_model_provider = None
        self._unsubscribed_threads.clear()
        for future in self._pending.values():
            if not future.done():
                future.cancel()
        self._pending.clear()
        if process is not None and process.returncode is None:
            if process.stdin is not None:
                process.stdin.close()
                try:
                    await process.stdin.wait_closed()
                except Exception:
                    pass
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except asyncio.TimeoutError:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
        tasks = [task for task in (self._reader_task, self._stderr_task) if task is not None]
        for task in tasks:
            if task is not None and not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._reader_task = None
        self._stderr_task = None
        self._api_key = None

    def _cancel_idle_shutdown(self) -> None:
        task = self._idle_shutdown_task
        if task is None:
            return
        self._idle_shutdown_task = None
        task.cancel()

    def _schedule_idle_shutdown(self) -> None:
        if not self.is_running or self._active_run_count > 0 or self._idle_shutdown_task is not None:
            return
        self._idle_shutdown_task = asyncio.create_task(self._close_after_idle())

    async def _close_after_idle(self) -> None:
        try:
            await asyncio.sleep(self.IDLE_SHUTDOWN_SECONDS)
            while self.is_running and self._active_run_count == 0:
                try:
                    if await self._can_close_idle():
                        await self.close()
                        return
                    self.lifecycle_error = None
                except Exception as exc:
                    # Unknown state must protect live work, never guess idle.
                    self.lifecycle_error = f"idle shutdown: {exc}"
                await asyncio.sleep(self.IDLE_RECHECK_SECONDS)
        except asyncio.CancelledError:
            return
        finally:
            if self._idle_shutdown_task is asyncio.current_task():
                self._idle_shutdown_task = None

    async def _write(self, payload: dict[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None or process.returncode is not None:
            raise AppError("app_server_not_running", "Codex app-server is not running.", 503)
        async with self._write_lock:
            process.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            await process.stdin.drain()

    async def _read_stdout(self) -> None:
        process = self._process
        assert process is not None
        assert process.stdout is not None
        reader_error: Exception | None = None
        try:
            while True:
                line = await process.stdout.readline()
                if not line:
                    break
                try:
                    message = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                method = message.get("method")
                if "id" in message and isinstance(method, str):
                    params = dict(message.get("params") or {})
                    params[SERVER_REQUEST_ID_KEY] = message["id"]
                    notification = AppServerNotification(method, params)
                    await self._dispatch_notification(notification)
                    continue
                if "id" in message:
                    request_id = message["id"]
                    future = self._pending.pop(request_id, None)
                    if future is None or future.done():
                        continue
                    if "error" in message:
                        future.set_exception(_app_server_error(message["error"]))
                    else:
                        future.set_result(message.get("result") or {})
                    continue
                if isinstance(method, str):
                    notification = AppServerNotification(method, message.get("params") or {})
                    await self._dispatch_notification(notification)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            reader_error = exc
            self.lifecycle_error = f"stdout reader: {type(exc).__name__}: {exc}"
            if process.returncode is None:
                process.terminate()
        finally:
            message = "Codex app-server stdout reader stopped."
            if reader_error is not None:
                message = f"{message} {type(reader_error).__name__}: {reader_error}"
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(AppError("app_server_closed", message, 503))
            self._pending.clear()
            exit_notification = AppServerNotification(
                "app_server/exited",
                {"message": message},
            )
            await self._dispatch_notification(exit_notification)

    async def _read_stderr(self) -> None:
        process = self._process
        assert process is not None
        assert process.stderr is not None
        while True:
            line = await process.stderr.readline()
            if not line:
                break
            decoded = line.decode("utf-8", errors="replace").rstrip()
            self._stderr_tail.append(decoded.replace(self._api_key, "<redacted>") if self._api_key else decoded)
            self._stderr_tail = self._stderr_tail[-80:]

    def _env(self) -> dict[str, str]:
        if self.provider == OPENAI_API_PROVIDER:
            home = api_home(self.config.app_data_dir)
            return codex_process_env(self.config, home, home / "sqlite", include_deepseek=False)
        if self.provider == DEEPSEEK_PROVIDER:
            return codex_process_env(
                self.config,
                self.config.deepseek_codex_home,
                self.config.deepseek_codex_sqlite_home,
            )
        return codex_process_env(self.config)

    def _command_args(self, codex: str, model_provider: str | None = None) -> list[str]:
        args = [codex]
        if self.config.auto_compact_token_limit > 0:
            args.extend(
                [
                    "-c",
                    f"model_auto_compact_token_limit={self.config.auto_compact_token_limit}",
                    "-c",
                    f'model_auto_compact_token_limit_scope="{self.config.auto_compact_token_limit_scope}"',
                ]
            )
        provider = model_provider or self.provider or self._desired_model_provider
        if provider == WINDOWS_CODEX_PROVIDER:
            args.extend(["-c", 'forced_login_method="chatgpt"'])
        if provider == WINDOWS_OPENAI_API_PROVIDER:
            args.extend(["-c", 'forced_login_method="api"', "-c", 'model_provider="openai"', "-c", 'openai_base_url="https://api.openai.com/v1"'])
        if provider == OPENAI_API_PROVIDER:
            args.extend(["-c", 'cli_auth_credentials_store="ephemeral"', "-c", 'forced_login_method="api"',
                         "-c", 'model_provider="openai"', "-c", 'openai_base_url="https://api.openai.com/v1"'])
        if provider == DEEPSEEK_PROVIDER:
            catalog_path = ensure_model_catalog(self.config.app_data_dir)
            args.extend(
                [
                    "-c",
                    'model="deepseek-v4-flash"',
                    "-c",
                    'model_provider="deepseek"',
                    "-c",
                    f"model_catalog_json={json.dumps(str(catalog_path), ensure_ascii=False)}",
                    "-c",
                    'model_providers.deepseek.name="DeepSeek"',
                    "-c",
                    'model_providers.deepseek.base_url="https://api.deepseek.com/"',
                    "-c",
                    'model_providers.deepseek.env_key="DEEPSEEK_API_KEY"',
                    "-c",
                    'model_providers.deepseek.wire_api="responses"',
                ]
            )
        args.extend(["app-server", "--listen", "stdio://"])
        return args

    def environment_diagnostics(self) -> dict[str, Any]:
        env = self._last_env
        sock = env.get("SSH_AUTH_SOCK")
        return {
            "captured": bool(env),
            "sshAgentConfigured": bool(sock),
            "sshAgentSocketExists": bool(sock and Path(sock).exists()),
            "provider": self.provider or self._active_model_provider or self._desired_model_provider,
            "activeRunCount": self._active_run_count,
            "pendingRequestCount": len(self._pending),
            "subscriptionCount": len(self._subscribers),
            "notificationQueueDepth": sum(queue.qsize() for queue in self._subscribers),
            "unsubscribedThreadCount": len(self._unsubscribed_threads),
            "idleShutdownScheduled": self._idle_shutdown_task is not None,
            "stdoutReaderAlive": self._reader_task is not None and not self._reader_task.done(),
            "stderrReaderAlive": self._stderr_task is not None and not self._stderr_task.done(),
            "lifecycleError": self.lifecycle_error,
        }


class AppServerClientPool:
    def __init__(self, config: Config, codex_runner: CodexRunner) -> None:
        self._clients = {
            "openai": AppServerClient(config, codex_runner, "openai"),
            OPENAI_API_PROVIDER: AppServerClient(config, codex_runner, OPENAI_API_PROVIDER),
            DEEPSEEK_PROVIDER: AppServerClient(config, codex_runner, DEEPSEEK_PROVIDER),
            OPENCODE_PROVIDER: OpenCodeClient(config.app_data_dir / "opencode-service"),
            WINDOWS_CODEX_PROVIDER: AppServerClient(config, codex_runner, WINDOWS_CODEX_PROVIDER),
            WINDOWS_OPENAI_API_PROVIDER: AppServerClient(config, codex_runner, WINDOWS_OPENAI_API_PROVIDER),
        }
        # The OpenAI client is the default lifecycle target. DeepSeek joins
        # the shutdown set once it is actually selected.
        self._used_providers = {"openai"}

    def client_for_provider(self, provider: str) -> AppServerClient | OpenCodeClient:
        normalized = _normalize_provider(provider)
        self._used_providers.add(normalized)
        return self._clients[normalized]

    def diagnostics(self) -> dict[str, dict[str, Any]]:
        return {provider: client.environment_diagnostics() | {"running": client.is_running} for provider, client in self._clients.items()}

    async def close(self) -> None:
        await asyncio.gather(*(self._clients[provider].close() for provider in self._used_providers))


def _notification_matches_route(notification: AppServerNotification, route: tuple[str, str | None]) -> bool:
    thread_id, turn_id = route
    params = notification.params
    if params.get("threadId") != thread_id:
        return False
    if turn_id is None:
        return True
    if notification.method == "turn/completed":
        turn = params.get("turn")
        return isinstance(turn, dict) and turn.get("id") == turn_id
    return params.get("turnId") == turn_id


def _link_global_agents_files(primary_home: Path, provider_home: Path) -> None:
    for name in ("AGENTS.md", "AGENTS.override.md"):
        source = primary_home / name
        destination = provider_home / name
        if source == destination or not source.is_file():
            continue
        if destination.exists() or destination.is_symlink():
            continue
        try:
            destination.symlink_to(source)
        except FileExistsError:
            # Another app-server start may have created the same link after
            # the existence check. Never replace an existing provider file.
            continue


def _normalize_provider(provider: str | None) -> str:
    if provider is None:
        return "openai"
    if provider not in {"openai", DEEPSEEK_PROVIDER, OPENAI_API_PROVIDER, OPENCODE_PROVIDER, *WINDOWS_PROVIDERS}:
        raise AppError("invalid_provider", "Unknown Codex provider.", 400)
    return provider


def _app_server_error(error: dict[str, Any]) -> AppError:
    message = error.get("message") if isinstance(error, dict) else None
    return AppError("app_server_error", str(message or "Codex app-server request failed."), 502, {"error": error})
