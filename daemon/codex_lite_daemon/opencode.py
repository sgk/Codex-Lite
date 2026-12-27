"""OpenCode v2 adapter for the daemon's existing run and notification contracts."""

from __future__ import annotations

import asyncio
import base64
import mimetypes
import os
import re
import shutil
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from .errors import AppError
from .process_env import codex_search_path, ssh_agent_socket_from_login_shell

OPENCODE_PROVIDER = "opencode"
OPENCODE_PREFIX = "opencode:"
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,100}")
EFFORTS = {"minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
MAX_ATTACHMENTS_BYTES = 20_000_000


def executable() -> str | None:
    if os.name == "nt":
        return None
    return shutil.which("opencode", path=codex_search_path())


def _process_env(binary: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in {
        "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TERM", "TZ", "WSL_DISTRO_NAME",
        "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
    } or k.startswith("LC_")}
    env["PATH"] = str(Path(binary).parent) + os.pathsep + os.defpath
    if agent_socket := ssh_agent_socket_from_login_shell():
        env["SSH_AUTH_SOCK"] = agent_socket
    return env


@dataclass
class _Turn:
    id: str
    latest: str
    created: float
    task: asyncio.Task | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    changed: float = field(default_factory=time.monotonic)
    inputs: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class _ApprovalRoute:
    session_id: str
    cwd: str
    save_patterns: tuple[str, ...]


class OpenCodeClient:
    def __init__(self, cwd: Path) -> None:
        self._cwd = cwd
        self._lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        self._http: httpx.AsyncClient | None = None
        self._queues: dict[asyncio.Queue, tuple[str, str | None]] = {}
        self._turns: dict[str, _Turn] = {}
        self._interrupting: set[str] = set()
        self._approval_routes: dict[str, _ApprovalRoute] = {}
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
            try:
                self._process = await asyncio.create_subprocess_exec(
                    binary, "serve", "--hostname", "127.0.0.1", "--port", "0",
                    cwd=self._cwd, env=_process_env(binary), stdin=asyncio.subprocess.DEVNULL,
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
            except asyncio.CancelledError:
                await self._close()
                raise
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
        tasks = [turn.task for turn in self._turns.values() if turn.task is not None]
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
        if method == "opencode/usage-status":
            try:
                await self._require_key(p["cwd"])
            except AppError as exc:
                if exc.code == "opencode_api_key_required":
                    return {"apiKeyConfigured": False}
                raise
            return {"apiKeyConfigured": True}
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
            profile = str(p.get("permissions") or ":read-only")
            native = profile == ":workspace" and p.get("approvalPolicy") == "on-request" and p.get("approvalsReviewer") == "auto_review"
            await self._call("PATCH", path, {"permissions": _permissions(profile, native=native)})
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
            tid, created = await self._prompt(path, p["input"], message_id=p.get("messageId"))
            current = self._turns[sid] = _Turn(tid, tid, created)
            current.inputs.add(tid)
            current.task = asyncio.create_task(self._watch(sid, current, path, p["cwd"]))
            return {"turn": {"id": tid}}
        if method == "turn/steer":
            current = self._turns.get(sid)
            if current is None:
                raise AppError("opencode_no_active_turn", "OpenCode: no active turn.", 409)
            async with current.lock:
                if self._turns.get(sid) is not current or current.id != p.get("expectedTurnId"):
                    raise AppError("opencode_no_active_turn", "OpenCode: no active turn.", 409)
                if sid in self._interrupting:
                    raise AppError("opencode_busy", "OpenCodeの停止処理中です。", 409)
                message_id = p["messageId"]
                attempted_at = time.time() * 1000
                try:
                    data = await self._prompt(path, p["input"], message_id=message_id)
                except AppError as exc:
                    if exc.status_code >= 500:
                        # The provider may have accepted the prompt before the reply was lost.
                        current.latest, current.created = message_id, attempted_at
                        current.changed = time.monotonic()
                        current.inputs.add(message_id)
                    raise
                current.latest, current.created = data
                current.changed = time.monotonic()
                current.inputs.add(message_id)
                return {"turn": {"id": current.id}}
        if method == "opencode/steer-receipt":
            message_id = p["messageId"]
            # An accepted prompt lives either in the inbox or in the delivered history.
            pending = (await self._call("GET", path + "/inbox")).get("data", [])
            if any(row.get("id") == message_id for row in pending):
                return {"accepted": True}
            try:
                await self._call("GET", path + "/message/" + quote(message_id, safe=""))
                return {"accepted": True}
            except AppError as exc:
                if exc.status_code != 404:
                    raise
                return {"accepted": False}
        if method == "opencode/restart-status":
            if sid in await self._active():
                return {"status": "active"}
            session = (await self._call("GET", path))["data"]
            inbox = (await self._call("GET", path + "/inbox")).get("data", [])
            if (session.get("outcome") == "succeeded" and not inbox and
                    (session.get("time", {}).get("idle") or 0) >= p["acceptedAtMs"]):
                found, _, _ = await self._visible_replies(path, p["turnId"])
                if found:
                    return {"status": "completed"}
            return {"status": "incomplete"}
        if method == "turn/interrupt":
            current = self._turns.get(sid)
            if current is None or current.id != p.get("turnId"):
                return {}
            async with current.lock:
                if self._turns.get(sid) is not current or sid in self._interrupting:
                    return {}
                self._interrupting.add(sid)
                try:
                    result = await self._call("POST", path + "/interrupt", params={"resume": "false"})
                    pending = (await self._call("GET", path + "/inbox")).get("data", [])
                    for row in pending:
                        message_id = row.get("id")
                        if message_id in current.inputs:
                            await self._call("DELETE", path + "/inbox/" + quote(message_id, safe=""))
                    return result
                finally:
                    self._interrupting.discard(sid)
        raise AppError("opencode_unsupported", f"OpenCodeでは {method} を利用できません。", 409)

    async def _prompt(self, path: str, items: list[dict], *, message_id: str | None = None) -> tuple[str, float]:
        body: dict[str, Any] = {"text": items[0]["text"]}
        if message_id is not None:
            body.update(id=message_id, delivery="steer")
        if len(items) > 1:
            body["files"] = await asyncio.to_thread(_attachment_payload, items[1:])
        accepted = (await self._call("POST", path + "/prompt", body)).get("data", {})
        tid, created = accepted.get("id"), (accepted.get("time") or {}).get("created")
        if not isinstance(tid, str) or not tid.startswith("msg_") or not isinstance(created, (float, int)) or (message_id is not None and tid != message_id):
            raise AppError("opencode_protocol", "OpenCodeの送信受付を確認できませんでした。", 502)
        return tid, created

    async def respond_server_request(self, request_id: str, result: dict) -> None:
        route = self._approval_routes.get(request_id)
        if route is None:
            raise AppError("approval_not_found", "OpenCodeの承認要求は既に終了しています。", 404)
        decision = {"accept": "once", "acceptAlways": "always", "decline": "reject", "cancel": "reject"}.get(result.get("decision"))
        path = f"/api/session/{quote(route.session_id, safe='')}"
        if decision == "always":
            if not route.save_patterns:
                raise AppError("approval_decision_unavailable", "このOpenCode要求はプロジェクトに許可を保存できません。", 400)
            session = (await self._call("GET", path))["data"]
            if session.get("location", {}).get("directory") != route.cwd or not await self._can_save_project_approval(route.cwd):
                raise AppError("approval_project_changed", "許可の保存先を確認できません。常に許可は送信しませんでした。", 409)
        if not decision:
            raise AppError("approval_decision_unavailable", "このOpenCode要求には使えない判断です。", 400)
        await self._call("POST", f"{path}/permission/{quote(request_id, safe='')}/reply", {"decision": decision})

    async def _can_save_project_approval(self, cwd: str) -> bool:
        # Do not save a rule for the catch-all project, a parent repository or another worktree.
        try:
            location = await self._call("GET", "/api/location", params={"location[directory]": cwd})
        except AppError:
            return False  # Still show the approval, but don't offer to persist it.
        project = location.get("project") or {}
        return bool(project.get("id") and project["id"] != "global" and project.get("directory") == cwd and project.get("canonical") == cwd)

    async def _watch(self, sid: str, turn: _Turn, path: str, cwd: str) -> None:
        from .app_server import SERVER_REQUEST_ID_KEY

        tid = turn.id
        pending: set[str] = set()
        displayed: set[str] = set()
        in_progress: set[str] = set()
        reported_usage: set[str] = set()
        can_save: bool | None = None
        try:
            while True:
                latest = turn.latest
                active = sid in await self._active()
                if active:
                    approvals = (await self._call("GET", path + "/permission")).get("data", [])
                    current = set()
                    for approval in approvals:
                        aid = approval["id"]
                        current.add(aid)
                        if aid not in pending:
                            resources = approval.get("resources") or []
                            action = str(approval.get("action") or "tool")
                            patterns = _approval_save_patterns(action, approval.get("save"))
                            if patterns and can_save is None:
                                can_save = await self._can_save_project_approval(cwd)
                            saved = patterns if can_save else ()
                            self._approval_routes[aid] = _ApprovalRoute(sid, cwd, saved)
                            await self._emit(sid, tid, "item/commandExecution/requestApproval", {
                                SERVER_REQUEST_ID_KEY: aid, "availableDecisions": ["accept", "decline"] + (["acceptAlways"] if saved else []),
                                "reason": f"OpenCode: {action}", "command": "\n".join(str(s) for s in resources), "cwd": cwd,
                                "savePatterns": list(saved),
                            })
                    for aid in pending - current:
                        self._approval_routes.pop(aid, None)
                        await self._emit(sid, tid, "serverRequest/resolved", {"requestId": aid})
                    pending = current
                found, replies, user_ids = await self._visible_replies(path, tid)
                if latest != turn.latest:
                    continue
                usage = []
                for reply in replies:
                    item_id = reply["id"]
                    completed = (reply.get("time") or {}).get("completed")
                    if completed and item_id not in reported_usage and isinstance(reply.get("tokens"), dict):
                        reported_usage.add(item_id)
                        usage.append({"id": item_id, "completedAtMs": completed, "tokens": reply["tokens"], "cost": reply.get("cost")})
                    content = reply.get("content", [])
                    text = "\n".join(p["text"] for p in content if p.get("type") == "text" and isinstance(p.get("text"), str))
                    tool_calls = reply.get("finish") == "tool-calls"
                    if active and item_id not in in_progress and not reply.get("time", {}).get("completed"):
                        in_progress.add(item_id)
                        await self._emit(sid, tid, "item/started", {"item": {"id": item_id, "type": "reasoning"}})
                    earlier_reply = latest != tid and (reply.get("time", {}).get("created") or turn.created) < turn.created
                    if item_id not in displayed and (not active or ((tool_calls or earlier_reply) and reply.get("time", {}).get("completed"))) and text.strip():
                        displayed.add(item_id)
                        phase = "commentary" if tool_calls or earlier_reply else "final_answer"
                        await self._emit(sid, tid, "item/completed", {
                            "item": {"type": "agentMessage", "id": item_id, "text": text, "phase": phase},
                        })
                if usage:
                    await self._emit(sid, tid, "opencode/usage", {"samples": usage})
                if not active:
                    async with turn.lock:
                        if latest != turn.latest:
                            continue
                        session = (await self._call("GET", path))["data"]
                        outcome = session.get("outcome")
                        if (session.get("time", {}).get("idle") or 0) >= turn.created and (
                            outcome in {"failed", "interrupted"} or (outcome == "succeeded" and found and latest in user_ids)
                        ):
                            # A steer that acquires the lock after this point must start a separate turn.
                            self._turns.pop(sid, None)
                            if outcome == "failed":
                                await self._emit(sid, tid, "app_server/exited", {"message": "OpenCodeの実行が失敗しました。認証・残高・モデル設定を確認してください。"})
                            else:
                                await self._emit(sid, tid, "turn/completed", {"turn": {"id": tid, "status": "interrupted" if outcome == "interrupted" else "completed"}})
                            return
                        if time.monotonic() - turn.changed > 15:
                            raise AppError("opencode_unconfirmed", "OpenCodeで送信の実行を確認できません。自動再送は行いません。", 502)
                await asyncio.sleep(1)
        except (AppError, KeyError, TypeError, ValueError) as exc:
            message = exc.message if isinstance(exc, AppError) else "OpenCodeの実行通知の形式が不正です。"
            await self._emit(sid, tid, "app_server/exited", {"message": message})
        finally:
            for aid in pending:
                self._approval_routes.pop(aid, None)
            if self._turns.get(sid) is turn:
                self._turns.pop(sid, None)

    async def _visible_replies(self, path: str, tid: str) -> tuple[bool, list[dict], set[str]]:
        query = {"limit": "50", "order": "desc"}
        replies = []
        user_ids: set[str] = set()
        for _ in range(8):
            result = await self._call("GET", path + "/message", params=query)
            for message in result["data"]:
                if message["type"] == "user":
                    user_ids.add(message["id"])
                if message["id"] == tid:
                    return True, list(reversed(replies)), user_ids
                if message["type"] == "assistant":
                    replies.append(message)
            cursor = (result.get("cursor") or {}).get("next")
            if not cursor:
                return False, [], set()
            query = {"cursor": cursor}
        raise AppError("opencode_history_limit", "OpenCodeの今回の指示を履歴内で特定できません。", 502)


def _thread(session: dict) -> dict:
    return {"id": session["id"], "createdAt": session["time"]["created"] / 1000,
            "updatedAt": session["time"]["updated"] / 1000}


def _attachment_payload(items: list[dict]) -> list[dict[str, str]]:
    # An inbox item can be consumed after the Web agent has removed its staging file.
    remaining = MAX_ATTACHMENTS_BYTES
    files = []
    for item in items:
        path = Path(item["path"])
        try:
            with path.open("rb") as stream:
                data = stream.read(remaining + 1)
        except OSError as exc:
            raise AppError("opencode_attachment", "OpenCodeへ送る添付ファイルを読み込めませんでした。", 400) from exc
        if len(data) > remaining:
            raise AppError("opencode_attachment", "OpenCodeの添付ファイルは合計20 MBまでです。", 400)
        remaining -= len(data)
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        files.append({"uri": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}", "name": item.get("name") or path.name})
    return files


def _approval_save_patterns(action: str, value: Any) -> tuple[str, ...]:
    # Do not expose native "always" for an entire tool or an unknown/sensitive action.
    if action not in {"shell", "edit"} or not isinstance(value, list) or not value or len(value) > 20:
        return ()
    if any(not isinstance(rule, str) or len(rule) > 1000 or not any(ch.isalnum() for ch in rule) or any(ord(ch) < 32 for ch in rule) for rule in value):
        return ()
    return tuple(value)


def _permissions(profile: str, *, native: bool = False) -> list[dict[str, str]]:
    # Without a wildcard override, OpenCode applies its native defaults and configured permission rules.
    rules = [] if native else [{"action": "*", "resource": "*", "effect": "ask"}]
    denied = ["external_directory", "automation", "automation_create", "task", "subagent", "question", "webfetch", "websearch"]
    if profile == ":read-only":
        denied += ["edit", "write", "patch", "shell"]
    return rules + [{"action": action, "resource": "*", "effect": "deny"} for action in denied]
