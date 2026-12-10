"""OpenCode v2 adapter for the daemon's existing run and notification contracts."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import signal
import time
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import quote

import httpx

from .errors import AppError

OPENCODE_PROVIDER = "opencode"
OPENCODE_PREFIX = "opencode:"
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,100}")
EFFORTS = {"minimal", "low", "medium", "high", "xhigh", "max", "ultra"}


def executable() -> str | None:
    from .process_env import codex_search_path

    return shutil.which("opencode", path=codex_search_path())


class _Turn(NamedTuple):
    id: str
    task: asyncio.Task


class OpenCodeClient:
    def __init__(self, cwd: Path) -> None:
        self._cwd = cwd
        self._lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        self._http: httpx.AsyncClient | None = None
        self._queues: dict[asyncio.Queue, tuple[str, str | None]] = {}
        self._turns: dict[str, _Turn] = {}
        self._interrupting: set[str] = set()
        self._approval_routes: dict[str, str] = {}
        self._idle: asyncio.TimerHandle | None = None
        self._leases = 0

    @property
    def is_running(self) -> bool:
        return self._http is not None and self._process is not None and self._process.returncode is None

    def environment_diagnostics(self) -> dict:
        return {"executable": executable()}

    async def ensure_started(self) -> None:
        async with self._lock:
            if self.is_running:
                return
            await self._close()
            binary = executable()
            if not binary:
                raise AppError("opencode_missing", "WSLにOpenCode v2をインストールしてください。", 503)
            self._cwd.mkdir(parents=True, exist_ok=True)
            env = {k: v for k, v in os.environ.items() if k in {
                "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TERM", "TZ", "WSL_DISTRO_NAME",
                "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
            } or k.startswith("LC_")}
            env["PATH"] = str(Path(binary).parent) + os.pathsep + os.defpath
            try:
                self._process = await asyncio.create_subprocess_exec(
                    binary, "serve", "--hostname", "127.0.0.1", "--port", "0",
                    cwd=self._cwd, env=env, stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True,
                )
                assert self._process.stdout is not None
                async with asyncio.timeout(12):
                    address = (await self._process.stdout.readline()).decode().strip()
                    auth = (await self._process.stdout.readline()).decode().strip()
                    url = re.fullmatch(r"server listening on (http://127\.0\.0\.1:[0-9]+)", address)
                    password = re.fullmatch(r"server password (\S{24,256})", auth)
                    if not url or not password:
                        raise ValueError("invalid server handshake")
                    self._http = httpx.AsyncClient(base_url=url[1], auth=("opencode", password[1]), trust_env=False, timeout=15)
                    await self._call("GET", "/api/info")
            except (OSError, ValueError, TimeoutError, AppError) as exc:
                await self._close()
                raise AppError("opencode_start_failed", f"OpenCode v2のローカルサーバーを開始できませんでした（{type(exc).__name__}）。", 503) from None

    async def prepare(self) -> None:
        await self.ensure_started()
        self._schedule_idle()

    def acquire_run(self) -> None:
        self._leases += 1
        if self._idle:
            self._idle.cancel()
            self._idle = None

    async def release_run(self) -> None:
        self._leases = max(0, self._leases - 1)
        self._schedule_idle()

    def _schedule_idle(self) -> None:
        if self._idle:
            self._idle.cancel()
        self._idle = asyncio.get_running_loop().call_later(900, lambda: asyncio.create_task(self._close_if_idle()))

    async def _close_if_idle(self) -> None:
        async with self._lock:
            if not self._leases and not self._turns and self.is_running:
                # Unknown state or any live session must not be killed by idle cleanup.
                try:
                    active = await self._active()
                except AppError:
                    self._schedule_idle()
                    return
                if not active and not self._leases and not self._turns:
                    await self._close()
                    return
                self._schedule_idle()

    async def close(self) -> None:
        async with self._lock:
            await self._close()

    async def _close(self) -> None:
        if self._idle:
            self._idle.cancel()
            self._idle = None
        tasks = [turn.task for turn in self._turns.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._turns.clear()
        self._approval_routes.clear()
        if self._http is not None:
            await self._http.aclose()
            self._http = None
        if self._process is not None:
            proc, self._process = self._process, None
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    await asyncio.wait_for(proc.wait(), 4)
                except TimeoutError:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await proc.wait()
                except ProcessLookupError:
                    await proc.wait()

    async def _call(self, method: str, path: str, body: dict | None = None, **kwargs) -> dict:
        http = self._http
        if http is None:
            raise AppError("opencode_stopped", "OpenCodeのローカルサーバーが停止しています。", 503)
        try:
            response = await http.request(method, path, json=body, **kwargs)
        except httpx.HTTPError as exc:
            raise AppError("opencode_transport", f"OpenCodeとのローカル通信に失敗しました（{type(exc).__name__}）。", 502) from None
        if response.is_error:
            # Upstream bodies can include headers, credentials, or prompt data.
            code = "thread_not_found" if response.status_code == 404 and path.startswith("/api/session/") else "opencode_request_failed"
            raise AppError(code, f"OpenCode {method} {path} が失敗しました（HTTP {response.status_code}）。", response.status_code)
        if response.status_code == 204:
            return {}
        try:
            obj = response.json()
            if not isinstance(obj, dict):
                raise ValueError()
            return obj
        except ValueError:
            raise AppError("opencode_protocol", "OpenCodeからの応答形式が不正です。", 502) from None

    async def _active(self) -> dict:
        active = (await self._call("GET", "/api/session/active")).get("data")
        if not isinstance(active, dict):
            raise AppError("opencode_protocol", "OpenCodeの実行状態を確認できません。", 502)
        return active

    async def _require_key(self, cwd: str | None = None) -> None:
        query = {"location[directory]": cwd} if cwd else {}
        deadline = time.monotonic() + 3
        while True:
            integrations = (await self._call("GET", "/api/integration", params=query)).get("data", [])
            openai = next((i for i in integrations if i.get("id") == "openai"), None)
            if openai is not None:
                break
            # A new location can return an incomplete catalog while its plugins load.
            # Only poll the read-only snapshot; never retry authentication or a send.
            if time.monotonic() >= deadline:
                raise AppError("opencode_integration_unavailable", "OpenCodeでOpenAI連携の読み込みを確認できませんでした。", 503)
            await asyncio.sleep(0.5)
        connections = openai.get("connections", [])
        if not any(c.get("type") == "credential" and c.get("method") == "key" and not c.get("status") for c in connections) or any(
            c.get("method") in {"oauth", "external"} and not c.get("status") for c in connections
        ):
            raise AppError("opencode_api_key_required", "OpenCodeの /connect でOpenAI APIキー認証を設定してください。", 409)

    def subscribe_queue(self, thread_id: str, turn_id: str | None = None) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=128)
        self.bind_queue(queue, thread_id, turn_id)
        return queue

    def bind_queue(self, queue: asyncio.Queue, thread_id: str, turn_id: str | None = None) -> None:
        self._queues[queue] = (thread_id, turn_id)

    def unsubscribe_queue(self, queue: asyncio.Queue) -> None:
        self._queues.pop(queue, None)

    async def _emit(self, sid: str, tid: str, method: str, data: dict) -> None:
        from .app_server import AppServerNotification

        note = AppServerNotification(method, {"threadId": sid, "turnId": tid, **data})
        for queue, route in list(self._queues.items()):
            if route in {(sid, None), (sid, tid)}:
                if queue.full():
                    # An overrun is visible and terminal; don't block shutdown or drop a terminal event.
                    while not queue.empty():
                        queue.get_nowait()
                    queue.put_nowait(AppServerNotification("app_server/exited", {"message": "OpenCodeの進行通知が処理上限を超えました。"}))
                else:
                    queue.put_nowait(note)

    async def request(self, method: str, params: dict | None = None, timeout: float | None = None) -> dict:
        await self.ensure_started()
        try:
            return await self.request_if_running(method, params, timeout)
        finally:
            if not self._leases:
                self._schedule_idle()

    async def request_if_running(self, method: str, params: dict | None = None, timeout: float | None = None) -> dict:
        p = params or {}
        sid = str(p.get("threadId") or "")
        path = "/api/session/" + quote(sid, safe="")
        if method == "model/list":
            await self._require_key()
            models = (await self._call("GET", "/api/model")).get("data", [])
            return {"data": [
                {"id": m["id"].removeprefix("openai/"), "supportedReasoningEfforts": [
                    {"reasoningEffort": v["id"]} for v in (m.get("variants") or [])
                    if isinstance(v, dict) and isinstance(v.get("id"), str) and v["id"] in EFFORTS
                ]} for m in models if isinstance(m, dict) and m.get("providerID") == "openai" and
                isinstance(m.get("id"), str) and MODEL_ID.fullmatch(m["id"].removeprefix("openai/")) and
                m.get("type") == "chat" and m.get("enabled") is not False
            ]}
        if method == "thread/start":
            await self._require_key(p["cwd"])
            result = await self._call("POST", "/api/session", {
                "location": {"directory": p["cwd"]},
                "agent": "build",
                "permissions": _permissions(":read-only"),
            })
            return {"thread": _thread(result["data"])}
        if method == "thread/settings/update":
            if sid in self._turns:
                raise AppError("opencode_busy", "OpenCodeが実行中です。完了後に設定してください。", 409)
            model = str(p.get("model") or "")
            if not MODEL_ID.fullmatch(model):
                raise AppError("opencode_model_required", "OpenCodeのOpenAI APIモデルを選択してください。", 422)
            ref = {"providerID": "openai", "id": model}
            if p.get("effort"):
                ref["variant"] = p["effort"]
            await self._call("PATCH", path, {"permissions": _permissions(str(p.get("permissions") or ":read-only"))})
            return await self._call("POST", path + "/model", {"model": ref})
        if method == "thread/name/set":
            return await self._call("PATCH", path, {"title": p["name"]})
        if method in {"thread/archive", "thread/unarchive"}:
            await self._call("PATCH", path, {"archived": method == "thread/archive"})
            return {}
        if method == "thread/delete":
            return await self._call("DELETE", path)
        if method == "thread/read":
            current = self._turns.get(sid)
            if current:
                return {"thread": {"id": sid, "status": {"type": "active"}}}
            active = await self._active()
            return {"thread": {"id": sid, "status": {"type": "active" if sid in active else "idle"}}}
        if method == "thread/turns/list":
            return {"data": []}
        if method == "turn/start":
            if sid in self._interrupting or sid in self._turns or sid in await self._active():
                raise AppError("opencode_busy", "このOpenCodeセッションは実行中です。", 409)
            session = (await self._call("GET", path))["data"]
            if session.get("location", {}).get("directory") != p["cwd"]:
                raise AppError("opencode_location_changed", "OpenCodeセッションと現在のプロジェクトの場所が一致しません。", 409)
            if (session.get("model") or {}).get("providerID") != "openai":
                raise AppError("opencode_model_required", "OpenCodeセッションにOpenAI APIモデルが設定されていません。", 422)
            await self._require_key(p["cwd"])
            reply = await self._prompt(path, p["input"])
            tid = reply.get("data", {}).get("id")
            if not isinstance(tid, str) or not tid.startswith("msg_"):
                raise AppError("opencode_protocol", "OpenCodeの送信受付IDを取得できませんでした。", 502)
            self._turns[sid] = _Turn(tid, asyncio.create_task(self._watch(sid, tid, path, p["cwd"])))
            return {"turn": {"id": tid}}
        if method == "turn/steer":
            raise AppError("opencode_steer_unsupported", "OpenCodeの実行終了後に次の指示を送信してください。", 409)
        if method == "turn/interrupt":
            current = self._turns.get(sid)
            if current is None or current.id != p.get("turnId") or sid in self._interrupting:
                return {}
            self._interrupting.add(sid)
            try:
                return await self._call("POST", path + "/interrupt")
            finally:
                self._interrupting.discard(sid)
        raise AppError("opencode_unsupported", f"OpenCodeでは {method} を利用できません。", 409)

    async def _prompt(self, path: str, items: list[dict]) -> dict:
        body: dict[str, Any] = {"text": items[0]["text"]}
        if len(items) > 1:
            body["files"] = [{"uri": Path(i["path"]).as_uri(), "name": i.get("name") or Path(i["path"]).name} for i in items[1:]]
        return await self._call("POST", path + "/prompt", body)

    async def respond_server_request(self, request_id: str, result: dict) -> None:
        sid = self._approval_routes.get(request_id)
        if sid is None:
            raise AppError("approval_not_found", "OpenCodeの承認要求は既に終了しています。", 404)
        decision = {"accept": "once", "decline": "reject", "cancel": "reject"}.get(result.get("decision"))
        if not decision:
            raise AppError("approval_decision_unavailable", "OpenCodeでは今回のみ承認できます。", 400)
        await self._call("POST", f"/api/session/{quote(sid, safe='')}/permission/{quote(request_id, safe='')}/reply", {"decision": decision})

    async def _watch(self, sid: str, tid: str, path: str, cwd: str) -> None:
        from .app_server import SERVER_REQUEST_ID_KEY

        started = time.monotonic()
        pending: set[str] = set()
        displayed: set[str] = set()
        in_progress: set[str] = set()
        try:
            while True:
                active = sid in await self._active()
                if active:
                    approvals = (await self._call("GET", path + "/permission")).get("data", [])
                    current = set()
                    for approval in approvals:
                        aid = approval["id"]
                        current.add(aid)
                        if aid not in pending:
                            self._approval_routes[aid] = sid
                            resources = approval.get("resources") or []
                            action = str(approval.get("action") or "tool")
                            await self._emit(sid, tid, "item/commandExecution/requestApproval", {
                                SERVER_REQUEST_ID_KEY: aid, "availableDecisions": ["accept", "decline"],
                                "reason": f"OpenCode: {action}", "command": "\n".join(str(s) for s in resources), "cwd": cwd,
                            })
                    for aid in pending - current:
                        self._approval_routes.pop(aid, None)
                        await self._emit(sid, tid, "serverRequest/resolved", {"requestId": aid})
                    pending = current
                found, replies = await self._visible_replies(path, tid)
                for reply in replies:
                    item_id = reply["id"]
                    content = reply.get("content", [])
                    text = "\n".join(p["text"] for p in content if p.get("type") == "text" and isinstance(p.get("text"), str))
                    tool_calls = reply.get("finish") == "tool-calls"
                    if active and item_id not in in_progress and not reply.get("time", {}).get("completed"):
                        in_progress.add(item_id)
                        await self._emit(sid, tid, "item/started", {"item": {"id": item_id, "type": "reasoning"}})
                    if item_id not in displayed and (not active or (tool_calls and reply.get("time", {}).get("completed"))) and text.strip():
                        displayed.add(item_id)
                        phase = "commentary" if tool_calls else "final_answer"
                        await self._emit(sid, tid, "item/completed", {
                            "item": {"type": "agentMessage", "id": item_id, "text": text, "phase": phase},
                        })
                if not active and found:
                    session = (await self._call("GET", path))["data"]
                    outcome = session.get("outcome")
                    if outcome == "failed":
                        await self._emit(sid, tid, "app_server/exited", {"message": "OpenCodeの実行が失敗しました。認証・残高・モデル設定を確認してください。"})
                    elif outcome == "interrupted":
                        await self._emit(sid, tid, "turn/completed", {"turn": {"id": tid, "status": "interrupted"}})
                    elif outcome == "succeeded":
                        await self._emit(sid, tid, "turn/completed", {"turn": {"id": tid, "status": "completed"}})
                    if outcome in {"failed", "interrupted", "succeeded"}:
                        return
                if not active and time.monotonic() - started > 15:
                    raise AppError("opencode_unconfirmed", "OpenCodeで送信の実行を確認できません。自動再送は行いません。", 502)
                await asyncio.sleep(1)
        except (AppError, KeyError, TypeError, ValueError) as exc:
            message = exc.message if isinstance(exc, AppError) else "OpenCodeの実行通知の形式が不正です。"
            await self._emit(sid, tid, "app_server/exited", {"message": message})
        finally:
            for aid in pending:
                self._approval_routes.pop(aid, None)
            self._turns.pop(sid, None)

    async def _visible_replies(self, path: str, tid: str) -> tuple[bool, list[dict]]:
        query = {"limit": "50", "order": "desc"}
        replies = []
        for _ in range(8):
            result = await self._call("GET", path + "/message", params=query)
            for message in result["data"]:
                if message["id"] == tid:
                    return True, list(reversed(replies))
                if message["type"] == "assistant":
                    replies.append(message)
            cursor = (result.get("cursor") or {}).get("next")
            if not cursor:
                return False, []
            query = {"cursor": cursor}
        raise AppError("opencode_history_limit", "OpenCodeの今回の指示を履歴内で特定できません。", 502)


def _thread(session: dict) -> dict:
    return {"id": session["id"], "createdAt": session["time"]["created"] / 1000,
            "updatedAt": session["time"]["updated"] / 1000}


def _permissions(profile: str) -> list[dict[str, str]]:
    rules = [{"action": "*", "resource": "*", "effect": "ask"}]
    denied = ["external_directory", "automation", "automation_create", "task", "question", "webfetch", "websearch"]
    if profile == ":read-only":
        denied += ["edit", "write", "patch", "shell"]
    return rules + [{"action": action, "resource": "*", "effect": "deny"} for action in denied]
