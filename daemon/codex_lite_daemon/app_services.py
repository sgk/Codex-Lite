from __future__ import annotations

import hashlib

import asyncio
import base64
import json
import logging
import mimetypes
import re
import shlex
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .app_server import SERVER_REQUEST_ID_KEY, AppServerClient, AppServerNotification
from .deepseek import DEEPSEEK_PROVIDER, model_provider_for_model, read_deepseek_balance
from .db import Database
from .handoff import DELETE_TIMEOUT_ERROR, PREVIEW_PROMPT, Handoff, confirmed_handoff, ensure_unshared_history, remove_deleted_handoff_archive, switch_history
from .history_store import HistoryStore
from .errors import AppError
from .dynamic_tools import LIST_AUTOMATIONS_TOOL, CodexLiteDynamicTools
from .provider_context import PROVIDER_CONTEXT_PREFIX
from .openai_api import OPENAI_API_PROVIDER, codex_model, read_openai_api_key
from .opencode import MODEL_ID as OPENCODE_MODEL_ID, OPENCODE_PREFIX, OPENCODE_PROVIDER
from .run_service import EventHub
from .services import ChatService, MessageService, ProjectService
from .transcript_import import JSONL_HISTORY_PROVIDERS, TranscriptImportService, TranscriptSession
from .usage_tracking import UsageTrackingService
from .windows_runtime import WINDOWS_CODEX_PROVIDER, WINDOWS_OPENAI_API_PROVIDER, WINDOWS_PROVIDERS, require_windows_working_directory, windows_history_home, windows_model_for_choice, windows_path_to_wsl
from .util.ids import new_id
from .util.time import utc_now


EXACT_HISTORY_PROVIDERS = {OPENAI_API_PROVIDER, OPENCODE_PROVIDER, *WINDOWS_PROVIDERS}
REASONING_PROGRESS_BATCH_SECONDS = 0.15
REASONING_PROGRESS_MAX_BATCH_CHARS = 4096
CANCEL_IDLE_WAIT_SECONDS = 15.0
CANCEL_IDLE_POLL_SECONDS = 0.1
THREAD_DELETE_TIMEOUT_SECONDS = 120
RUN_STATE_RECONCILE_SECONDS = 5.0
IDLE_RECONCILE_NOTIFICATION_GRACE_SECONDS = 0.5
OVERLOAD_RETRY_DELAYS_SECONDS = (30.0, 60.0, 120.0)
PROVIDER_CONTEXT_MAX_CHARS = 32000
INLINE_ACTIVITY_IMAGE_MAX_BYTES = 1_500_000
APPROVAL_REQUEST_METHODS = {
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
}
APPROVAL_DECISIONS = {"accept", "acceptForSession", "acceptAlways", "decline", "cancel"}


@dataclass
class AppServerRuntimeSettings:
    permission_profile: str
    approval_policy: str
    model: str
    reasoning_effort: str = ""
    approvals_reviewer: str = "user"


class AppServerThreadService:
    def __init__(self, projects: ProjectService, chats: ChatService, messages: MessageService, transcripts: TranscriptImportService, app_server: AppServerClient, settings: AppServerRuntimeSettings, dynamic_tools: CodexLiteDynamicTools | None = None) -> None:
        self.projects = projects
        self.chats = chats
        self.messages = messages
        self.transcripts = transcripts
        self.app_server = app_server
        self.settings = settings
        self.dynamic_tools = dynamic_tools
        self.history = HistoryStore(messages.db)
        self._archive_operation_lock = asyncio.Lock()
        self.history_operation_chats: set[str] = set()

    async def list_chats(self, project_id: str, sync: bool = False) -> list[dict]:
        project = self.projects.get_project_row(project_id)
        if sync:
            await asyncio.to_thread(self.transcripts.index_project, project)
            await self._index_running_windows_children(project)
        return self.chats.list_chats(project_id)

    async def _index_running_windows_children(self, project: dict) -> None:
        db = self.chats.db
        project_id = project["id"]
        roots = db.fetchall("""SELECT t.thread_id FROM chat_provider_threads t JOIN chats c ON c.id=t.chat_id
                            WHERE t.provider=? AND c.project_id=? AND c.archived_at IS NULL""",
                            (WINDOWS_CODEX_PROVIDER, project_id))
        if not roots:
            return
        client = _app_server_for_provider(self.app_server, WINDOWS_CODEX_PROVIDER)
        if not getattr(client, "is_running", False):
            return
        rows = await self._native_thread_list(project["path"], archived=False, subagents=True, running_only=True)
        active = await asyncio.to_thread(self._windows_import_sessions, rows)
        known = {row["thread_id"] for row in roots}
        already_mapped = {row["thread_id"] for row in db.fetchall("SELECT thread_id FROM chat_provider_threads")}
        children = []
        pending = [session for session in active if session.id not in already_mapped]
        while pending:
            ready = [session for session in pending if session.parent_thread_id in known and session.id not in known]
            if not ready:
                break
            children.extend(ready)
            known.update(session.id for session in ready)
            pending = [session for session in pending if session.id not in known]
        if children:
            await asyncio.to_thread(self.transcripts.index_project, project, {Path(project["path"]): children})

    def add_history_status(self, project_id: str, chats: list[dict]) -> None:
        if not chats:
            return
        rows = self.chats.db.fetchall(
            """SELECT c.id, c.model, c.codex_session_id, c.transcript_path AS primary_path,
                      t.provider, t.thread_id, t.transcript_path, t.history_initialized
               FROM chats c LEFT JOIN chat_provider_threads t ON t.chat_id=c.id
               WHERE c.project_id=? AND c.archived_at IS NULL""",
            (project_id,),
        )
        by_chat: dict[str, list[dict]] = {}
        for row in rows:
            by_chat.setdefault(row["id"], []).append(row)

        pending: dict[str, dict[str, tuple[str, str | None]]] = {}
        for chat in chats:
            sources = by_chat.get(chat["id"])
            if not sources:
                continue
            primary = sources[0]
            provider = model_provider_for_model(primary["model"] if primary["model"] is not None else self.settings.model)
            if provider not in JSONL_HISTORY_PROVIDERS:
                continue  # OpenCode's sessions do not have Codex rollout files.
            source = next((row for row in sources if row["provider"] == provider), None)
            if source:
                thread_id = source["thread_id"]
                path = source["transcript_path"]
                if thread_id == primary["codex_session_id"]:
                    path = path or primary["primary_path"]
                if not path and not source["history_initialized"]:
                    continue  # app-server may create a thread before writing its first turn.
            elif (
                provider == "openai"
                and primary["codex_session_id"]
                and primary["primary_path"]
                and not any(row["thread_id"] == primary["codex_session_id"] for row in sources)
            ):
                # Imported OpenAI chats can predate the provider mapping.
                thread_id = primary["codex_session_id"]
                path = primary["primary_path"]
            else:
                continue  # First use of this provider.
            pending.setdefault(provider, {})[chat["id"]] = (thread_id, path)

        missing_by_chat = {
            chat_id: provider
            for provider, sources in pending.items()
            for chat_id in self.transcripts.missing_active_transcripts(provider, sources)
        }
        for chat in chats:
            if chat["id"] in missing_by_chat:
                chat["missingHistoryProvider"] = missing_by_chat[chat["id"]]

    async def get_chat(self, project_id: str, chat_id: str) -> dict:
        return self.chats.get_chat(project_id, chat_id)

    async def create_chat(self, project_id: str, title: str | None = None, settings: AppServerRuntimeSettings | None = None) -> dict:
        project = self.projects.get_project_row(project_id)
        runtime_settings = replace(settings or self.settings)
        provider = model_provider_for_model(runtime_settings.model)
        _validate_api_model(runtime_settings.model)
        app_server = _app_server_for_provider(self.app_server, provider)
        start_params: dict[str, Any] = {"cwd": project["path"]}
        if codex_model(runtime_settings.model):
            start_params["model"] = codex_model(runtime_settings.model)
            if provider == DEEPSEEK_PROVIDER:
                start_params["modelProvider"] = provider
        _add_dynamic_tools(start_params, self.dynamic_tools)
        response = await app_server.request("thread/start", start_params)
        thread = response["thread"]
        await _apply_codex_lite_thread_settings(app_server, thread["id"], runtime_settings)
        clean_title = (title or "New Chat").strip() or "New Chat"
        await app_server.request("thread/name/set", {"threadId": thread["id"], "name": clean_title})
        chat = _chat_out(project_id, thread) | {"title": clean_title}
        result = self.chats.upsert_chat_index(
            project_id,
            chat["id"],
            chat["title"],
            chat["codexSessionId"],
            chat["createdAt"],
            chat["updatedAt"],
        )
        self.chats.update_chat_settings(project_id, result["id"], _runtime_settings_values(runtime_settings))
        self.chats.upsert_provider_thread(
            project_id,
            result["id"],
            model_provider_for_model(runtime_settings.model),
            str(thread["id"]),
            history_initialized=False,
        )
        return result

    async def update_chat(self, project_id: str, chat_id: str, title: str | None) -> dict:
        chat = self.chats.get_chat_row(project_id, chat_id)
        clean_title = (title or "").strip()
        if not clean_title:
            raise AppError("validation_error", "Chat title must not be empty.")
        updated = self.chats.update_chat(project_id, chat_id, clean_title)
        provider_threads = self.chats.list_provider_threads(project_id, chat_id)
        if provider_threads:
            for provider_thread in provider_threads:
                app_server = _app_server_for_provider(self.app_server, str(provider_thread["provider"]))
                try:
                    await app_server.request("thread/name/set", {"threadId": str(provider_thread["thread_id"]), "name": clean_title})
                except AppError:
                    pass
        else:
            thread_id = str(chat.get("codex_session_id") or chat_id)
            runtime_settings = self.settings_for_chat(project_id, chat_id)
            app_server = _app_server_for_provider(self.app_server, model_provider_for_model(runtime_settings.model))
            try:
                await app_server.request("thread/name/set", {"threadId": thread_id, "name": clean_title})
            except AppError:
                pass
        return updated

    async def archive_chat(self, project_id: str, chat_id: str) -> dict:
        async with self._archive_operation_lock:
            root = self.chats.get_chat_row(project_id, chat_id)
            children = await self._subagent_histories(project_id, self._history_sources(project_id, root))
            async with self._guard_family(chat_id, children, deleting=False):
                await self._archive_subagents(project_id, children)
                archived = await self._archive_one_chat(project_id, chat_id, strict=bool(children))
                return archived | ({"archivedChildIds": [child["id"] for child, _, _ in children]} if children else {})

    async def _archive_subagents(self, project_id, children) -> None:
        for child, sources, native_archived in children:
            for provider, thread_id, _ in sources:
                if native_archived and thread_id == child.get("codex_session_id"):
                    continue
                client = _app_server_for_provider(self.app_server, provider)
                await client.request("thread/archive", {"threadId": thread_id})
            if self.chats.db.fetchone("SELECT 1 FROM chats WHERE id=? AND project_id=?", (child["id"], project_id)):
                self.chats.archive_chat(project_id, child["id"])
            self.chats.db.execute("UPDATE subagent_archive_queue SET done=1 WHERE thread_id=?", (child["codex_session_id"],))

    async def chat_subagent_targets(self, project_id: str, chat_id: str) -> dict:
        histories = await self._chat_subagent_histories(project_id, chat_id)
        return {
            "archivableIds": [child["id"] for child, _, archived in histories if self._subagent_can_archive(child, archived)],
            "deletableIds": [child["id"] for child, _, _ in histories],
        }

    @staticmethod
    def _subagent_can_archive(child: dict, native_archived: bool) -> bool:
        return not native_archived or ("archived_at" in child and child["archived_at"] is None)

    async def change_chat_subagents(self, project_id: str, chat_id: str, *, deleting: bool, expected_ids: set[str]) -> dict:
        async with self._archive_operation_lock:
            histories = await self._chat_subagent_histories(project_id, chat_id)
            if not deleting:
                histories = [entry for entry in histories if self._subagent_can_archive(entry[0], entry[2])]
            ids = [child["id"] for child, _, _ in histories]
            if set(ids) != expected_ids:
                raise AppError("subagent_targets_changed", "対象のサブエージェントが変わりました。メニューを開き直してください。", 409)
            async with self._guard_family(chat_id, histories, deleting=deleting):
                if deleting:
                    for child, sources, _ in histories:
                        await self._delete_history(project_id, child["id"], sources)
                else:
                    await self._archive_subagents(project_id, histories)
            return {"changedIds": ids}

    async def _chat_subagent_histories(self, project_id: str, chat_id: str):
        root = self.chats.get_chat_row(project_id, chat_id)
        histories = await self._subagent_histories(project_id, self._history_sources(project_id, root))
        tombstones = {row["thread_id"] for row in self.chats.db.fetchall("SELECT thread_id FROM handoff_hidden_threads")}
        return [entry for entry in histories if entry[0]["id"] != chat_id and entry[0]["codex_session_id"] not in tombstones]

    async def _archive_one_chat(self, project_id: str, chat_id: str, *, strict: bool = False) -> dict:
        chat = self.chats.get_chat_row(project_id, chat_id)
        provider_threads = self.chats.list_provider_threads(project_id, chat_id)
        if provider_threads:
            archive_targets = [(str(item["provider"]), str(item["thread_id"])) for item in provider_threads]
        else:
            runtime_settings = self.settings_for_chat(project_id, chat_id)
            archive_targets = [(model_provider_for_model(runtime_settings.model), candidate) for candidate in _candidate_thread_ids(chat_id, chat.get("codex_session_id"))]
        for provider, candidate_thread_id in archive_targets:
            app_server = _app_server_for_provider(self.app_server, provider)
            try:
                await app_server.request("thread/archive", {"threadId": candidate_thread_id})
            except AppError:
                if strict:
                    raise
                # Codex Lite hides the row locally when app-server cannot
                # archive it. A later metadata sync may restore it if needed.
                continue
        # Imported JSONL sessions may no longer be known to app-server. They
        # still need to disappear from Codex Lite's active list.
        return self.chats.archive_chat(project_id, chat_id)

    def settings_for_chat(self, project_id: str, chat_id: str) -> AppServerRuntimeSettings:
        stored = self.chats.get_chat_settings_row(project_id, chat_id)
        settings = replace(
            self.settings,
            permission_profile=stored.get("permission_profile") or self.settings.permission_profile,
            approval_policy=stored.get("approval_policy") or self.settings.approval_policy,
            approvals_reviewer=stored.get("approvals_reviewer") or self.settings.approvals_reviewer,
            model=stored["model"] if stored.get("model") is not None else self.settings.model,
            reasoning_effort=stored.get("reasoning_effort") or self.settings.reasoning_effort,
        )
        if any(value is None for value in stored.values()):
            self.chats.update_chat_settings(project_id, chat_id, _runtime_settings_values(settings))
        return settings

    async def delete_chat(self, project_id: str, chat_id: str) -> None:
        # Codex app surfaces archive as the normal way to remove a thread from
        # active lists. Keep this endpoint local-only instead of invoking
        # app-server's permanent delete operation.
        async with self._archive_operation_lock:
            root = self.chats.get_chat_row(project_id, chat_id)
            children = await self._subagent_histories(project_id, self._history_sources(project_id, root))
            with self.chats.db.transaction():
                for row in [*(child for child, _, _ in children), root]:
                    self._ensure_history_not_busy(row["id"])
                    self.chats.db.execute("DELETE FROM chats WHERE project_id=? AND id=?", (project_id, row["id"]))

    def _history_sources(self, project_id: str, chat: dict) -> list[tuple[str, str, str | None]]:
        chat_id = chat["id"]
        primary = chat.get("codex_session_id")
        sources = [
            (row["provider"], row["thread_id"],
             row["transcript_path"] or (chat.get("transcript_path") if row["thread_id"] == primary else None))
            for row in self.chats.list_provider_threads(project_id, chat_id)
        ]
        if primary and not any(thread_id == primary for _, thread_id, _ in sources):
            sources.append(("openai", primary, chat.get("transcript_path")))
        return sorted(sources, key=lambda source: (source[1] != primary, source[0] != "openai"))

    async def _subagent_histories(self, project_id: str, sources: list[tuple[str, str, str | None]]) -> list[tuple[dict, list[tuple[str, str, str | None]], bool]]:
        windows_roots = {thread_id for provider, thread_id, _ in sources if provider == WINDOWS_CODEX_PROVIDER}
        native_children = await self._native_subagent_histories(project_id, windows_roots) if windows_roots else []
        # WSL uses its state metadata. Never infer provider or parent from a title.
        state = self.transcripts.codex_state
        roots = {thread_id for provider, thread_id, _ in sources if provider == "openai"}
        if state is None or not roots:
            return native_children
        project_path = Path(self.projects.get_project_row(project_id)["path"]).resolve()
        metadata = await asyncio.to_thread(state.list_threads)
        hidden_ids = {thread.id for thread in metadata if thread.hidden}
        by_parent = {}
        for thread in metadata:
            if thread.parent_thread_id and thread.path == project_path and not thread.hidden:
                by_parent.setdefault(thread.parent_thread_id, []).append(thread)
        seen = set(roots)
        pending = list(sorted(roots))
        ordered = []
        while pending:
            for thread in by_parent.get(pending.pop(), []):
                if thread.id not in seen:
                    seen.add(thread.id)
                    pending.append(thread.id)
                    ordered.append(thread)
        # Do not silently apply just the parent operation if the native index
        # cannot confirm a descendant previously imported into this project.
        known = self.chats.db.fetchall(
            "SELECT codex_session_id, parent_thread_id FROM chats WHERE project_id=? AND parent_thread_id IS NOT NULL",
            (project_id,),
        )
        confirmed = seen | hidden_ids
        if any(row["parent_thread_id"] in seen and row["codex_session_id"] not in confirmed for row in known):
            raise AppError("subagent_history_unconfirmed", "子スレッドの履歴を確認できません。履歴を再確認してください。", 409)
        return [*self._resolve_subagent_histories(project_id, reversed(ordered)), *native_children]

    async def _native_thread_list(self, project_path: str | None, *, archived: bool, subagents: bool = False, running_only: bool = False) -> list[dict]:
        client = _app_server_for_provider(self.app_server, WINDOWS_CODEX_PROVIDER)
        request = client.request_if_running if running_only else client.request
        params = {"archived": archived, "limit": 100,
                  "currentAccountOnly": True, "useStateDbOnly": True}
        if project_path is not None:
            params["cwd"] = project_path
        if subagents:
            params["sourceKinds"] = ["subAgent", "subAgentThreadSpawn", "subAgentOther"]
        rows = []
        seen_cursors = set()
        while True:
            response = await request("thread/list", params)
            if not isinstance(response.get("data"), list):
                raise AppError("windows_history_unconfirmed", "Windows側のスレッド一覧を確認できませんでした。", 502)
            rows.extend(row for row in response["data"] if isinstance(row, dict))
            cursor = response.get("nextCursor")
            if cursor is None:
                return rows
            if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                raise AppError("windows_history_unconfirmed", "Windows側のスレッド一覧を最後まで確認できませんでした。", 502)
            seen_cursors.add(cursor)
            params["cursor"] = cursor

    async def windows_import_candidates(self, project_paths: list[str] | None = None) -> list[TranscriptSession]:
        rows = []
        for project_path in ([None] if project_paths is None else project_paths):
            rows.extend(await self._native_thread_list(project_path, archived=False))
        return await asyncio.to_thread(self._windows_import_sessions, rows)

    def _windows_import_sessions(self, rows: list[dict], archived: bool = False) -> list[TranscriptSession]:
        result = []
        distro = self.projects.config.wsl_distro_name
        for row in rows:
            thread_id, cwd, transcript = row.get("id"), row.get("cwd"), row.get("path")
            if not all(isinstance(value, str) and value for value in (thread_id, cwd, transcript)) or row.get("ephemeral") or _native_guardian(row):
                continue
            mapped = windows_path_to_wsl(cwd, distro)
            if mapped is None:
                continue
            try:
                project = Path(mapped).resolve(strict=True)
            except (OSError, ValueError, RuntimeError):
                continue
            if not project.is_dir() or (not self.projects.config.allow_mnt_c_projects and project.is_relative_to("/mnt/c")):
                continue
            history = self.transcripts.windows_history_path(thread_id, transcript, include_archived=archived, search=False)
            if history is None:
                continue
            result.append(TranscriptSession(
                thread_id, project, row.get("name") or row.get("preview") or "New Chat", history[1],
                timestamp=_iso_from_epoch(row.get("recencyAt") or row.get("updatedAt")),
                created_at=_iso_from_epoch(row.get("createdAt")),
                archived=archived, archived_state_known=archived,
                can_continue=True, continue_disabled_reason=None,
                parent_thread_id=row.get("parentThreadId") if isinstance(row.get("parentThreadId"), str) else None,
                provider=WINDOWS_CODEX_PROVIDER,
            ))
        return result

    async def _native_subagent_histories(self, project_id: str, roots: set[str]):
        project_path = str(self.projects.get_project_row(project_id)["path"])
        distro = self.projects.config.wsl_distro_name
        by_parent = {}
        hidden = set()
        for archived in (False, True):
            for row in await self._native_thread_list(project_path, archived=archived, subagents=True):
                thread_id, parent = row.get("id"), row.get("parentThreadId")
                if not isinstance(thread_id, str) or not isinstance(parent, str) or thread_id == parent:
                    continue
                if not _native_thread_has_cwd(row, project_path, distro):
                    continue
                if _native_guardian(row):
                    hidden.add(thread_id)
                    continue
                by_parent.setdefault(parent, []).append((row, archived))
        seen, pending, ordered = set(roots), sorted(roots), []
        while pending:
            for row, archived in by_parent.get(pending.pop(), []):
                thread_id = row["id"]
                if thread_id not in seen:
                    seen.add(thread_id)
                    pending.append(thread_id)
                    ordered.append((row, archived))
        known = self.chats.db.fetchall(
            "SELECT codex_session_id, parent_thread_id FROM chats WHERE project_id=? AND parent_thread_id IS NOT NULL",
            (project_id,),
        )
        if any(row["parent_thread_id"] in seen and row["codex_session_id"] not in seen | hidden for row in known):
            raise AppError("subagent_history_unconfirmed", "Windows側の子スレッドの履歴を確認できません。", 409)
        result = []
        for row, archived in reversed(ordered):
            thread_id = row["id"]
            owners = self.chats.db.fetchall("SELECT * FROM chats WHERE codex_session_id=? OR id=?", (thread_id, thread_id))
            if len(owners) > 1 or (owners and (owners[0]["project_id"] != project_id or owners[0]["codex_session_id"] != thread_id)):
                raise AppError("subagent_history_shared", "子スレッドの所属を一意に確認できません。", 409)
            child = owners[0] if owners else {"id": thread_id, "codex_session_id": thread_id}
            sources = self._history_sources(project_id, child) if owners else [(WINDOWS_CODEX_PROVIDER, thread_id, row.get("path"))]
            if not any(provider == WINDOWS_CODEX_PROVIDER and candidate == thread_id for provider, candidate, _ in sources):
                raise AppError("subagent_history_shared", "子スレッドの実行環境を確認できません。", 409)
            result.append((child, sources, archived))
        return result

    def _resolve_subagent_histories(self, project_id, threads):
        result = []
        for thread in threads:
            db = self.chats.db
            owners = db.fetchall("SELECT * FROM chats WHERE codex_session_id=? OR id=?", (thread.id, thread.id))
            if len(owners) > 1 or (owners and (owners[0]["project_id"] != project_id or owners[0]["codex_session_id"] != thread.id)):
                raise AppError("subagent_history_shared", "子スレッドの所属を一意に確認できません。", 409)
            child = owners[0] if owners else {"id": thread.id, "codex_session_id": thread.id}
            sources = self._history_sources(project_id, child) if owners else [
                ("openai", thread.id, str(thread.transcript_path) if thread.transcript_path else None)
            ]
            if not any(provider == "openai" and thread_id == thread.id for provider, thread_id, _ in sources):
                raise AppError("subagent_history_shared", "子スレッドの実行環境を確認できません。", 409)
            result.append((child, sources, thread.archived))
        return result

    def _ensure_history_not_busy(self, chat_id: str) -> None:
        if self.chats.db.fetchone("SELECT 1 FROM runs WHERE chat_id=? AND status IN ('queued', 'running') LIMIT 1", (chat_id,)):
            raise AppError("archive_busy", "親または子スレッドが実行中です。完了してからやり直してください。", 409)

    @asynccontextmanager
    async def _guard_family(self, chat_id, children, *, deleting: bool):
        ids = {chat_id, *(child["id"] for child, _, _ in children)}
        with self._hold_history_chats(ids):
            for target in ids:
                self._ensure_history_not_busy(target)
            for child, sources, native_archived in children:
                for provider, thread_id, _ in sources:
                    ensure_unshared_history(self.chats.db, child["id"], thread_id, active_only=False)
                    if native_archived and thread_id == child.get("codex_session_id") and not deleting:
                        continue
                    client = _app_server_for_provider(self.app_server, provider)
                    result = await client.request("thread/read", {"threadId": thread_id, "includeTurns": False})
                    status = ((result.get("thread") or {}).get("status") or {}).get("type")
                    if status in {"idle", "notLoaded"}:
                        try:
                            terminals = await client.request("thread/backgroundTerminals/list", {"threadId": thread_id, "limit": 1})
                        except AppError as exc:
                            # The terminal registry only contains loaded threads. The same
                            # ID was just found in history, so this does not mean it is missing.
                            if (status == "notLoaded" and exc.code == "app_server_error"
                                    and exc.message.strip() == f"thread not found: {thread_id}"):
                                continue
                            raise
                        if terminals.get("data") == [] and not terminals.get("nextCursor"):
                            continue
                    raise AppError("archive_busy", "子スレッドの処理が終了したことを確認できません。", 409)
            yield

    @contextmanager
    def _hold_history_chats(self, ids: set[str]):
        self.history_operation_chats.update(ids)
        try:
            yield
        finally:
            self.history_operation_chats.difference_update(ids)

    def _measure_history(self, project_path: str, sources: list[tuple[str, str, str | None]], archived: bool = False) -> dict:
        files = []
        counted = set()
        for provider, thread_id, saved_path in sources:
            if provider == OPENCODE_PROVIDER:
                continue
            if provider in WINDOWS_PROVIDERS:
                native = self.transcripts.windows_history_path(thread_id, saved_path, include_archived=archived, provider=provider)
                path = native[1] if native else None
            else:
                path = self.transcripts.find_transcript_path(
                    project_path, thread_id, saved_path, include_internal=provider != "openai", include_archived=archived,
                )
            if path is None or path in counted:
                continue
            try:
                size = path.stat().st_size
            except FileNotFoundError:
                continue
            counted.add(path)
            files.append({"provider": provider, "bytes": size})
        return {"totalBytes": sum(file["bytes"] for file in files), "files": files}

    def history_size(self, project_id: str, chat_id: str) -> dict:
        project = self.projects.get_project_row(project_id)
        with self.chats.db._lock:
            chat = self.chats.get_chat_row(project_id, chat_id)
            sources = self._history_sources(project_id, chat)
        return self._measure_history(project["path"], sources, chat["archived_at"] is not None)

    def _archived_histories(self, project_id: str, project_path: str, native_sessions: list[TranscriptSession] | None = None) -> dict[str, tuple[dict, list[tuple[str, str, str | None]]]]:
        db = self.chats.db
        with db._lock:
            rows = db.fetchall("SELECT * FROM chats WHERE project_id=? AND archived_at IS NOT NULL", (project_id,))
            known = {row["thread_id"] for row in db.fetchall(
                """SELECT id AS thread_id FROM chats UNION SELECT codex_session_id FROM chats
                   UNION SELECT thread_id FROM chat_provider_threads
                   UNION SELECT thread_id FROM handoff_hidden_threads""",
            )}
            result = {row["id"]: (row, self._history_sources(project_id, row)) for row in rows}
        for session in [*self.transcripts.archived_sessions(project_path), *(native_sessions or [])]:
            if session.id not in known:
                result[session.id] = (
                    {"id": session.id, "title": session.title, "archived_at": session.archived_at or session.timestamp,
                     "codex_session_id": session.id, "created_at": session.created_at, "updated_at": session.timestamp},
                    [(session.provider, session.id, str(session.transcript_path) if session.transcript_path else None)],
                )
        return result

    def list_archived_histories(self, project_id: str, native_sessions: list[TranscriptSession] | None = None) -> list[dict]:
        project_path = self.projects.get_project_row(project_id)["path"]
        result = [
            {"id": row["id"], "title": row["title"], "archivedAt": row["archived_at"],
             **self._measure_history(project_path, sources, archived=True)}
            for row, sources in self._archived_histories(project_id, project_path, native_sessions).values()
        ]
        return sorted(result, key=lambda row: (-row["totalBytes"], row["title"], row["id"]))

    async def windows_archived_histories(self, project_path: str) -> list[TranscriptSession]:
        if windows_history_home() is None:
            return []
        rows = await self._native_thread_list(project_path, archived=True)
        return await asyncio.to_thread(self._windows_import_sessions, rows, True)

    async def _find_archived_history(self, project_id: str, chat_id: str, project_path: str):
        known = await asyncio.to_thread(self._archived_histories, project_id, project_path)
        if chat_id in known:
            return known[chat_id]
        native = await self.windows_archived_histories(project_path)
        return (await asyncio.to_thread(self._archived_histories, project_id, project_path, native)).get(chat_id)

    async def delete_archived_history(self, project_id: str, chat_id: str) -> dict:
        project_path = self.projects.get_project_row(project_id)["path"]
        async with self._archive_operation_lock:
            entry = await self._find_archived_history(project_id, chat_id, project_path)
            if entry is None:
                raise AppError("archive_not_found", "アーカイブ済み履歴が見つかりません。", 404)
            children = await self._delete_family(project_id, chat_id, entry[1], archived_only=True)
        return {"deleted": True, **({"deletedChildIds": children} if children else {})}

    async def delete_chat_permanently(self, project_id: str, chat_id: str) -> dict:
        async with self._archive_operation_lock:
            chat = self.chats.get_chat_row(project_id, chat_id)
            if chat["archived_at"] is not None:
                raise AppError("chat_archived", "アーカイブ済み履歴の一覧から削除してください。", 409)
            children = await self._delete_family(project_id, chat_id, self._history_sources(project_id, chat))
        return {"deleted": True, **({"deletedChildIds": children} if children else {})}

    async def _delete_family(self, project_id: str, chat_id: str, sources, *, archived_only: bool = False) -> list[str]:
        children = await self._subagent_histories(project_id, sources)
        async with self._guard_family(chat_id, children, deleting=True):
            for _, thread_id, _ in sources:
                ensure_unshared_history(self.chats.db, chat_id, thread_id, active_only=False)
            for child, child_sources, _ in children:
                await self._delete_history(project_id, child["id"], child_sources)
            await self._delete_history(project_id, chat_id, sources, archived_only=archived_only)
        return [child["id"] for child, _, _ in children]

    async def restore_archived_history(self, project_id: str, chat_id: str) -> dict:
        project_path = self.projects.get_project_row(project_id)["path"]
        async with self._archive_operation_lock:
            entry = await self._find_archived_history(project_id, chat_id, project_path)
            if entry is None:
                raise AppError("archive_not_found", "アーカイブ済み履歴が見つかりません。", 404)
            chat, sources = entry
            db = self.chats.db
            if db.fetchone("SELECT 1 FROM runs WHERE chat_id=? AND status IN ('queued', 'running') LIMIT 1", (chat_id,)):
                raise AppError("archive_busy", "履歴の処理が実行中です。完了後に再試行してください。", 409)
            if db.fetchone(
                """SELECT 1 FROM handoff_cleanup WHERE archive_chat_id=? AND action='delete'
                   AND completed_at IS NULL AND (error IS NULL OR error=?)""",
                (chat_id, DELETE_TIMEOUT_ERROR),
            ):
                raise AppError("archive_busy", "削除の結果を確認できていない履歴は戻せません。", 409)
            if not sources:
                raise AppError("archive_restore_missing", "戻せる履歴ファイルがありません。", 409)

            paths = []
            for provider, thread_id, saved_path in sources:
                ensure_unshared_history(db, chat_id, thread_id, active_only=False)
                active_root, path = await asyncio.to_thread(
                    self.transcripts.locate_restorable_history, project_path, provider, thread_id, saved_path,
                )
                paths.append((provider, thread_id, active_root, path))

            # Restore secondary histories first to keep the primary chat archived
            # if a secondary provider fails partway through the operation.
            primary = chat.get("codex_session_id") or sources[0][1]
            restored = {}
            for provider, thread_id, active_root, path in sorted(paths, key=lambda item: item[1] == primary):
                if not path.is_relative_to(active_root):
                    client = _app_server_for_provider(self.app_server, provider)
                    response = await client.request("thread/unarchive", {"threadId": thread_id})
                    thread = response.get("thread") or {}
                    if not isinstance(thread, dict) or thread.get("id") != thread_id:
                        raise AppError("archive_restore_unconfirmed", "履歴の復元を確認できませんでした。", 502)
                    returned_path = thread.get("path")
                    _, path = await asyncio.to_thread(
                        self.transcripts.locate_restorable_history, project_path, provider, thread_id,
                        returned_path if isinstance(returned_path, str) else None,
                    )
                    if not path.is_relative_to(active_root):
                        raise AppError("archive_restore_unconfirmed", "復元後の履歴ファイルを確認できませんでした。", 502)
                restored[thread_id] = str(path)

            with db.transaction():
                if db.fetchone("SELECT 1 FROM chats WHERE id=? AND project_id=?", (chat_id, project_id)):
                    db.execute(
                        """UPDATE chats SET archived_at=NULL, can_continue=1, continue_disabled_reason=NULL,
                                  codex_session_id=?, transcript_path=?, updated_at=?
                           WHERE id=? AND project_id=?""",
                        (primary, restored[primary], utc_now(), chat_id, project_id),
                    )
                else:
                    self.chats.upsert_chat_index(
                        project_id, chat_id, chat["title"], primary, chat.get("created_at"), utc_now(), restored[primary],
                    )
                for provider, thread_id, _ in sources:
                    thread = self.chats.get_provider_thread(project_id, chat_id, provider)
                    if thread is None or thread["thread_id"] == thread_id:
                        self.chats.upsert_provider_thread(project_id, chat_id, provider, thread_id, restored[thread_id], history_initialized=True)
                primary_provider = next((provider for provider, thread_id, _ in sources if thread_id == primary), None)
                if primary_provider in WINDOWS_PROVIDERS:
                    choice = primary_provider + ":" if primary_provider == WINDOWS_OPENAI_API_PROVIDER else ""
                    self.chats.set_windows_execution(chat_id, True, choice, "", only_if_missing=True)
                db.executemany("DELETE FROM handoff_hidden_threads WHERE thread_id=?", [(thread_id,) for thread_id in restored])
                db.execute("DELETE FROM handoff_cleanup WHERE archive_chat_id=?", (chat_id,))
        return self.chats.get_chat(project_id, chat_id)

    async def _delete_history(self, project_id: str, chat_id: str, sources: list[tuple[str, str, str | None]], *, archived_only: bool = False) -> None:
        db = self.chats.db
        if db.fetchone("SELECT 1 FROM runs WHERE chat_id=? AND status IN ('queued', 'running') LIMIT 1", (chat_id,)):
            raise AppError("archive_busy", "履歴の処理が実行中です。完了後に再試行してください。", 409)
        for _, thread_id, _ in sources:
            ensure_unshared_history(db, chat_id, thread_id, active_only=False)
        for provider, thread_id, saved_path in sources:
            await self.delete_native_history(provider, thread_id, (saved_path,))
        with db.transaction():
            db.executemany("UPDATE subagent_archive_queue SET done=1 WHERE thread_id=?",
                           [(thread_id,) for _, thread_id, _ in sources])
            db.executemany("INSERT OR IGNORE INTO handoff_hidden_threads(thread_id) VALUES (?)",
                           [(thread_id,) for _, thread_id, _ in sources])
            db.execute(
                "DELETE FROM chats WHERE project_id=? AND id=? AND (?=0 OR archived_at IS NOT NULL)",
                (project_id, chat_id, archived_only),
            )

    async def delete_native_history(self, provider: str, thread_id: str, saved_paths: tuple[str | None, ...]) -> None:
        client = _app_server_for_provider(self.app_server, provider)
        try:
            await client.request("thread/delete", {"threadId": thread_id}, timeout=THREAD_DELETE_TIMEOUT_SECONDS)
        except AppError as exc:
            missing_rollout = exc.message.strip().casefold() == f"no rollout found for thread id {thread_id}".casefold()
            if exc.code != "app_server_timeout" and not (_is_thread_not_found(exc) or missing_rollout):
                raise
            if not await asyncio.to_thread(self.transcripts.confirms_history_deleted, provider, thread_id, saved_paths):
                raise

    def handoff_cleanup_rows(self, run_id: str | None = None) -> list[dict]:
        if run_id is None:
            predicate, value = "h.action='delete' AND h.error=?", DELETE_TIMEOUT_ERROR
        else:
            predicate, value = "h.run_id=? AND h.error IS NULL", run_id
        return self.chats.db.fetchall(
            f"""SELECT h.*, CASE WHEN a.codex_session_id=h.thread_id THEN a.transcript_path END AS transcript_path,
                   p.transcript_path AS provider_path
                FROM handoff_cleanup h JOIN chats a ON a.id=h.archive_chat_id
                LEFT JOIN chat_provider_threads p ON p.chat_id=a.id AND p.provider=h.provider AND p.thread_id=h.thread_id
                WHERE {predicate} AND h.completed_at IS NULL""",
            (value,),
        )

    def reconcile_handoff_delete_timeouts(self) -> None:
        db = self.chats.db
        for row in self.handoff_cleanup_rows():
            if self.transcripts.confirms_history_deleted(row["provider"], row["thread_id"], (row["transcript_path"], row["provider_path"])):
                with db.transaction():
                    db.execute(
                        "UPDATE handoff_cleanup SET completed_at=?, error=NULL WHERE run_id=? AND provider=? AND thread_id=?",
                        (utc_now(), row["run_id"], row["provider"], row["thread_id"]),
                    )
                    remove_deleted_handoff_archive(db, row["run_id"])

    async def list_messages(self, project_id: str, chat_id: str) -> list[dict]:
        return await asyncio.to_thread(self._read_messages, project_id, chat_id)

    def _read_messages(self, project_id: str, chat_id: str) -> list[dict]:
        with self.history.lock(chat_id):
            self._refresh_history(project_id, chat_id)
            return self.history.all_messages(chat_id)

    def _refresh_history(self, project_id: str, chat_id: str) -> None:
        project = self.projects.get_project_row(project_id)
        chat = self.chats.get_chat_row(project_id, chat_id)
        if chat.get("archived_at") is not None:
            raise AppError("chat_archived", "アーカイブ済みチャットの履歴は取り込みません。", 409)
        provider_threads = self.chats.list_provider_threads(project_id, chat_id)
        sources = []
        if provider_threads:
            for provider_thread in provider_threads:
                session_id = str(provider_thread["thread_id"])
                path = provider_thread.get("transcript_path")
                if provider_thread["provider"] == "openai" and session_id == str(chat.get("codex_session_id") or chat_id):
                    path = path or chat.get("transcript_path")
                sources.append((session_id, path, str(provider_thread["provider"])))
        else:
            session_ids = [str(chat.get("codex_session_id") or chat_id)]
            sources = [(session_id, chat.get("transcript_path"), "openai") for session_id in session_ids]
        active_paths = set()
        for session_id, path, provider in sources:
            resolved = self._resolve_transcript_path(project_id, project["path"], chat_id, session_id, path, provider)
            if resolved is not None:
                active_paths.add(str(resolved))
                self.history.import_source(chat_id, resolved)
        self.history.retention.prune_chat(chat_id)
        # A provider path may change after archival/rotation. Do not keep its
        # former messages as a second, stale source.
        for row in self.messages.db.fetchall("SELECT path FROM history_sources WHERE chat_id = ?", (chat_id,)):
            if row["path"] not in active_paths:
                with self.messages.db.transaction():
                    self.messages.db.execute("DELETE FROM history_sources WHERE chat_id = ? AND path = ?", (chat_id, row["path"]))
                    self.messages.db.execute("DELETE FROM history_transcript_messages WHERE chat_id = ? AND path = ?", (chat_id, row["path"]))
                    self.messages.db.execute("UPDATE history_checkpoint SET revision = -1 WHERE chat_id = ?", (chat_id,))
        revision_row = self.messages.db.fetchone("SELECT * FROM history_revision WHERE chat_id = ?", (chat_id,)) or {}
        revision = revision_row.get("revision", 0)
        event_reset = revision_row.get("event_reset", 0)
        checkpoint = self.messages.db.fetchone("SELECT * FROM history_checkpoint WHERE chat_id = ?", (chat_id,))
        if checkpoint and checkpoint["revision"] == revision and checkpoint["event_reset"] == event_reset:
            return
        transcript_messages = self.history.transcripts(chat_id)
        all_local_messages = self.messages.list_messages(project_id, chat_id)
        all_local_messages = _recover_truncated_local_conclusions(transcript_messages, all_local_messages)
        states = {}
        event_offset = 0
        if checkpoint and checkpoint["event_reset"] == event_reset:
            event_offset = checkpoint["event_offset"]
            states = {tuple(json.loads(row["state_key"])): json.loads(row["payload"]) for row in self.messages.db.fetchall(
                "SELECT state_key, payload FROM history_activity_state WHERE chat_id = ?", (chat_id,))}
        upper = self.messages.db.fetchone("SELECT COALESCE(MAX(rowid), 0) AS n FROM run_events")["n"]
        run_activity_messages, _ = _persisted_run_activity_messages(
            self.messages.db, chat_id, states=states, event_after=event_offset, event_until=upper,
            wsl_distro=self.projects.config.wsl_distro_name,
        )
        run_activity_windows = [(_parse_message_timestamp(str(row["started_at"] or "")),
                                _parse_message_timestamp(str(row["finished_at"])) if row["finished_at"] else datetime.now(timezone.utc))
                               for row in self.messages.db.fetchall("""SELECT started_at, finished_at FROM runs
                                   WHERE chat_id = ? AND EXISTS (SELECT 1 FROM run_events WHERE run_id = runs.id AND event = 'progress')""", (chat_id,))]
        if run_activity_messages:
            transcript_messages = [
                message
                for message in transcript_messages
                if str(message.get("role") or "").lower() != "status"
                or not _message_in_run_windows(message, run_activity_windows)
            ]
        # Once Lite has executed a turn, its local user/assistant rows are the
        # provider-neutral visible history.  Do not expose a DeepSeek
        # synthetic context prompt or duplicate the alternate provider's
        # assistant answer from JSONL. Imported/read-only chats have no local
        # run rows, so they continue to use the transcript as before.
        first_local = next((message for message in all_local_messages
                            if message.get("role") == "user" and message.get("runId")), None)
        if first_local is not None:
            # An imported conversation may predate Lite's own message rows.
            # Keep that native prefix when an API sibling joins the chat.
            native_boundary = (_message_timestamp(first_local)
                               if any(row["provider"] in EXACT_HISTORY_PROVIDERS for row in provider_threads) else None)
            transcript_messages = [
                message
                for message in transcript_messages
                if str(message.get("role") or "").lower() not in {"user", "assistant"}
                or (native_boundary is not None and _message_timestamp(message) < native_boundary)
            ]
            local_messages = all_local_messages
        else:
            local_messages = [
                message
                for message in all_local_messages
                if str(message.get("role") or "").lower() != "assistant"
            ]
        merged = _merge_messages(transcript_messages, [*local_messages, *run_activity_messages])
        self.history.replace_projection(chat_id, merged, revision, upper, event_reset, states)

    async def list_message_page(self, project_id: str, chat_id: str, limit: int, before_created_at: str | None, before_id: str | None) -> dict:
        # File I/O/JSON decoding must not block run notifications or submissions.
        return await asyncio.to_thread(self._read_message_page, project_id, chat_id, limit, before_created_at, before_id)

    def _read_message_page(self, project_id: str, chat_id: str, limit: int, before_created_at: str | None, before_id: str | None) -> dict:
        if before_created_at and not before_id:
            raise AppError("validation_error", "過去ページの取得にはメッセージIDが必要です。", 400)
        with self.history.lock(chat_id):
            self._refresh_history(project_id, chat_id)
            return self.history.page(chat_id, max(1, min(limit, 500)), before_id)

    def _resolve_transcript_path(self, project_id: str, project_path: str, chat_id: str, session_id: str, transcript_path: Any, provider: str) -> Path | None:
        if provider == OPENCODE_PROVIDER:
            return None
        if provider in WINDOWS_PROVIDERS:
            if transcript_path:
                native = self.transcripts.windows_history_path(session_id, str(transcript_path), search=False, provider=provider)
                return native[1] if native else None
            return None
        saved_path = str(transcript_path) if transcript_path else None
        include_internal = provider != "openai"
        resolved_path = self.transcripts.find_transcript_path(project_path, session_id, saved_path, include_internal=include_internal)
        if resolved_path is None:
            return None
        if provider == "openai":
            if saved_path != str(resolved_path):
                self.chats.update_chat_transcript_path(project_id, chat_id, str(resolved_path))
        provider_thread = self.chats.get_provider_thread(project_id, chat_id, provider)
        if provider_thread is not None and provider_thread.get("transcript_path") != str(resolved_path):
            self.chats.update_provider_thread_transcript_path(project_id, chat_id, provider, str(resolved_path))
        return resolved_path

    async def ensure_provider_thread(self, project_id: str, chat_id: str, project_path: str, settings: AppServerRuntimeSettings) -> dict:
        provider = model_provider_for_model(settings.model)
        existing = self.chats.get_provider_thread(project_id, chat_id, provider)
        if existing is not None:
            return existing

        chat = self.chats.get_chat_row(project_id, chat_id)
        if provider == "openai":
            primary_thread_id = _primary_openai_thread_id(chat, self.transcripts.config.codex_home)
            if primary_thread_id is not None:
                return self.chats.upsert_provider_thread(
                    project_id,
                    chat_id,
                    provider,
                    primary_thread_id,
                    chat.get("transcript_path"),
                    history_initialized=True,
                )
        app_server = _app_server_for_provider(self.app_server, provider)
        # Existing OpenAI sessions are safe to resume in the primary home.
        # A legacy DeepSeek mapping is only used when no dedicated home is
        # configured (primarily compatibility for embedded/test callers).
        dedicated_deepseek = provider == DEEPSEEK_PROVIDER and getattr(getattr(app_server, "config", None), "deepseek_codex_home", None) is not None
        existing_provider_threads = self.chats.list_provider_threads(project_id, chat_id)
        if provider in EXACT_HISTORY_PROVIDERS and not any(row["provider"] == "openai" for row in existing_provider_threads):
            original = _primary_openai_thread_id(chat, self.transcripts.config.codex_home)
            if original is not None:
                self.chats.upsert_provider_thread(project_id, chat_id, "openai", original, chat["transcript_path"], history_initialized=True)
            elif chat.get("codex_session_id"):
                original = str(chat["codex_session_id"])
                path = await asyncio.to_thread(self.transcripts.find_transcript_path, project_path, original)
                if path is not None:
                    self.chats.upsert_provider_thread(project_id, chat_id, "openai", original, str(path), history_initialized=True)
        legacy_thread_id = chat.get("codex_session_id") if not existing_provider_threads else None
        if provider == "openai" and legacy_thread_id and str(legacy_thread_id) != chat_id:
            # Preserve the historic Codex Lite candidate order for imported
            # rows: the Lite chat id was tried before the Codex metadata id.
            legacy_thread_id = chat_id
        if legacy_thread_id and (provider == "openai" or (provider == DEEPSEEK_PROVIDER and not dedicated_deepseek)):
            return self.chats.upsert_provider_thread(
                project_id,
                chat_id,
                provider,
                str(legacy_thread_id),
                chat.get("transcript_path") if provider == "openai" else None,
                history_initialized=True,
            )

        thread_id = await self.start_provider_thread(app_server, provider, project_path, settings, chat["title"])
        return self.chats.upsert_provider_thread(project_id, chat_id, provider, thread_id, history_initialized=False)

    async def start_provider_thread(
        self, app_server: Any, provider: str, project_path: str, settings: AppServerRuntimeSettings, title: str,
        *, handoff_staging: bool = False,
    ) -> str:
        start_params: dict[str, Any] = {"cwd": project_path}
        if codex_model(settings.model):
            start_params["model"] = codex_model(settings.model)
            if provider == DEEPSEEK_PROVIDER:
                start_params["modelProvider"] = provider
        _add_dynamic_tools(start_params, self.dynamic_tools)
        response = await app_server.request("thread/start", start_params)
        thread = response.get("thread") or {}
        thread_id = thread.get("id")
        if not isinstance(thread_id, str) or not thread_id:
            raise AppError("app_server_error", "thread/start did not return a thread id.", 502)
        if handoff_staging:
            self.chats.db.execute("INSERT INTO handoff_hidden_threads(thread_id) VALUES (?)", (thread_id,))
        await _apply_codex_lite_thread_settings(app_server, thread_id, settings)
        try:
            await app_server.request("thread/name/set", {"threadId": thread_id, "name": title or "New Chat"})
        except AppError:
            pass
        return thread_id

    async def context_for_provider(self, project_id: str, chat_id: str, provider: str, exclude_content: str | None = None, exclude_message_id: str | None = None) -> str:
        target_thread = self.chats.get_provider_thread(project_id, chat_id, provider)
        if target_thread is None:
            # A provider used for the first time needs the existing visible
            # conversation. Internal reasoning and tool/status rows are
            # filtered below.
            messages = await self.list_messages(project_id, chat_id)
        else:
            # Existing provider threads already contain their own history.
            # Pass only the canonical user/final-answer messages added since
            # that provider was last active, avoiding nested copies of its
            # entire transcript on every provider switch.
            checkpoint = str(target_thread.get("updated_at") or "")
            messages = [
                message
                for message in self.messages.list_messages(project_id, chat_id)
                if str(message.get("createdAt") or "") > checkpoint
            ]
        excluded = _message_content_key(exclude_content or "")
        entries: list[str] = []
        for message in messages:
            if exclude_message_id is not None and message.get("id") == exclude_message_id:
                continue
            role = str(message.get("role") or "").lower()
            if role not in {"user", "assistant"}:
                continue
            if role == "assistant" and str(message.get("kind") or "") != "conclusion":
                continue
            content = str(message.get("content") or "").strip()
            if (
                not content
                or content.startswith(PROVIDER_CONTEXT_PREFIX)
                or (excluded and role == "user" and _message_content_key(content) == excluded)
            ):
                continue
            label = "User" if role == "user" else "Assistant"
            entries.append(f"{label}: {content}")
        return _bounded_provider_context(entries)

    async def context_for_auth_switch(self, project_id: str, chat_id: str, provider: str, current_message_id: str) -> str:
        def snapshot() -> list[dict]:
            with self.history.lock(chat_id):
                self._refresh_history(project_id, chat_id)
                projected = self.history.all_messages(chat_id)
                first_local = next((m for m in projected if m.get("role") == "user" and m.get("runId")), None)
                if first_local is None:
                    return projected
                # Codex-native messages before the first Lite instruction are
                # not in the canonical local part of a Lite conversation.
                older = [m for m in self.history.transcripts(chat_id) if _message_timestamp(m) < _message_timestamp(first_local)]
                return _merge_messages(older, projected)

        previous = self.chats.db.fetchone("""SELECT MAX(COALESCE(finished_at, started_at)) AS cutoff FROM runs
            WHERE chat_id = ? AND provider = ? AND thread_id IS NOT NULL""", (chat_id, provider)) or {}
        target = self.chats.get_provider_thread(project_id, chat_id, provider) or {}
        boundary = previous.get("cutoff") or (target.get("updated_at") if target.get("history_initialized") else None)
        cutoff = _parse_message_timestamp(str(boundary)) if boundary else None
        entries = []
        for message in await asyncio.to_thread(snapshot):
            role, kind = message.get("role"), message.get("kind")
            if message.get("id") == current_message_id or (cutoff and _message_timestamp(message) <= cutoff):
                continue
            if (role, kind) not in {("user", "instruction"), ("assistant", "work"), ("assistant", "conclusion")}:
                continue
            text = str(message.get("content") or "")
            if text.strip():
                entries.append({"role": role, "text": text})
        if not entries:
            return ""
        context = json.dumps(entries, ensure_ascii=False)
        if len(context.encode("utf-8")) > 1024 * 1024:
            raise AppError("provider_context_too_large", "切り替えに必要な履歴が1 MiBを超えるため送信しません。", 413)
        return context


class AppServerUsageService:
    def __init__(self, app_server: AppServerClient, deepseek_balance_reader=read_deepseek_balance, usage_tracking: UsageTrackingService | None = None) -> None:
        self.app_server = app_server
        self.deepseek_balance_reader = deepseek_balance_reader
        self.usage_tracking = usage_tracking

    async def read_capacity(self, provider: str = "openai", *, sample_only: bool = False) -> dict:
        if provider in {OPENAI_API_PROVIDER, WINDOWS_OPENAI_API_PROVIDER, OPENCODE_PROVIDER}:
            return {"provider": provider, "fiveHour": None, "weekly": None, "deepseekBalance": None,
                    "codexCredits": None, "fetchedAt": utc_now()}
        if provider == DEEPSEEK_PROVIDER:
            return {
                "provider": DEEPSEEK_PROVIDER,
                "fiveHour": None,
                "weekly": None,
                "planType": None,
                "rateLimitReachedType": None,
                "resetCredits": None,
                "codexCredits": None,
                "deepseekBalance": await self.deepseek_balance_reader(),
                "fetchedAt": utc_now(),
            }
        app_server = _app_server_for_provider(self.app_server, provider)
        response = await app_server.request("account/rateLimits/read")
        rate_limits = response.get("rateLimits")
        if not isinstance(rate_limits, dict):
            raise AppError("usage_unavailable", "Codex usage capacity was not available.", 502)
        primary = _usage_window(rate_limits.get("primary"))
        secondary = _usage_window(rate_limits.get("secondary"))
        result = {
            "fiveHour": _window_for_minutes([primary, secondary], 300),
            "weekly": _window_for_minutes([primary, secondary], 10080),
            "planType": rate_limits.get("planType") if isinstance(rate_limits.get("planType"), str) else None,
            "rateLimitReachedType": rate_limits.get("rateLimitReachedType") if isinstance(rate_limits.get("rateLimitReachedType"), str) else None,
            "resetCredits": _reset_credits(response.get("rateLimitResetCredits")),
            "codexCredits": _codex_credits(rate_limits.get("credits")),
            "deepseekBalance": None,
            "fetchedAt": utc_now(),
        }
        if self.usage_tracking is not None:
            cycle_ends = self.usage_tracking.record_capacity(provider, result)
            if not sample_only:
                for key, kind in (("fiveHour", "five_hour"), ("weekly", "weekly")):
                    window = result[key]
                    if window is not None:
                        window["history"] = self.usage_tracking.capacity_history(provider, kind, cycle_ends.get(key))
                        # Plot the current value and history against the same cycle.
                        if key in cycle_ends:
                            window["resetsAt"] = cycle_ends[key]
                result["breakdown"] = self.usage_tracking.breakdown(provider)
        return result


@dataclass
class AppServerActiveRun:
    thread_id: str
    turn_id: str
    chat_id: str
    provider: str = "openai"
    status: str = "running"
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    reconnect_count: int = 0
    last_reconnect_at: str | None = None
    last_reconnect_message: str | None = None
    lease_released: bool = False
    replacing_idle_turn: bool = False
    steer_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    approval_control_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    instruction_revision: int = 0
    notification_queue: asyncio.Queue[AppServerNotification] | None = field(default=None, repr=False)
    pending_approvals: dict[str, dict[str, Any]] = field(default_factory=dict)
    watcher_alive: bool = False
    last_notification_at: str | None = None
    last_notification_method: str | None = None
    last_reconcile_at: str | None = None
    last_thread_status: str | None = None
    last_reconcile_error: str | None = None
    terminal_reason: str | None = None
    revision: int = 0
    last_persisted_at_monotonic: float = 0.0
    adopted: bool = False
    overload_retry_waiting: bool = False
    overload_retry_cancel: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    handoff: Handoff | None = field(default=None, repr=False)
    handoff_preview: bool = False
    settings: AppServerRuntimeSettings | None = field(default=None, repr=False)


def _app_server_for_provider(app_server: Any, provider: str) -> Any:
    client_for_provider = getattr(app_server, "client_for_provider", None)
    if callable(client_for_provider):
        return client_for_provider(provider)
    if provider in EXACT_HISTORY_PROVIDERS:
        raise AppError("provider_unavailable", "指定した専用の実行環境がありません。", 503)
    return app_server


def _validate_api_model(model: str) -> None:
    if model_provider_for_model(model) in WINDOWS_PROVIDERS:
        native_model = codex_model(model)
        if native_model and not OPENCODE_MODEL_ID.fullmatch(native_model):
            raise AppError("invalid_model", "Windows版Codexのモデル指定が無効です。", 422)
        return
    if model in {"openai:select", "openai-api:", "deepseek-", OPENCODE_PREFIX}:
        raise AppError("provider_model_required", "選択したプロバイダのモデルを選んでください。", 422)
    if model.startswith(OPENCODE_PREFIX):
        if not OPENCODE_MODEL_ID.fullmatch(model.removeprefix(OPENCODE_PREFIX)):
            raise AppError("opencode_model_required", "OpenCodeのOpenAI APIモデルを選択してください。", 422)
        return
    if model_provider_for_model(model) != OPENAI_API_PROVIDER:
        return
    if not codex_model(model) or codex_model(model).lower().startswith("deepseek-"):
        raise AppError("openai_api_model_required", "OpenAI APIで使用するモデルを選択してください。", 422)
    if not read_openai_api_key():
        raise AppError("openai_api_key_missing", "WSLの ~/.config/codex-lite/openai.env にOpenAI APIキーを設定してください。", 409)


def _runtime_settings_values(settings: AppServerRuntimeSettings) -> dict[str, str]:
    return {
        "permission_profile": settings.permission_profile,
        "approval_policy": settings.approval_policy,
        "approvals_reviewer": settings.approvals_reviewer,
        "model": settings.model,
        "reasoning_effort": settings.reasoning_effort,
    }


def _add_dynamic_tools(params: dict[str, Any], dynamic_tools: CodexLiteDynamicTools | None) -> None:
    if dynamic_tools is None:
        return
    params["dynamicTools"] = dynamic_tools.specs
    params["developerInstructions"] = dynamic_tools.developer_instructions


def _latest_provider(provider_threads: list[dict]) -> str | None:
    if not provider_threads:
        return None
    latest = max(provider_threads, key=lambda item: str(item.get("updated_at") or ""))
    provider = latest.get("provider")
    return str(provider) if provider else None


def _primary_openai_thread_id(chat: dict, codex_home: Path) -> str | None:
    thread_id = chat.get("codex_session_id")
    transcript_path = chat.get("transcript_path")
    if not isinstance(thread_id, str) or not thread_id or not isinstance(transcript_path, str) or not transcript_path:
        return None
    try:
        transcript = Path(transcript_path).resolve()
        home = codex_home.resolve()
    except OSError:
        return None
    if transcript.suffix != ".jsonl" or not transcript.is_file():
        return None
    if any(transcript.is_relative_to(home / child) for child in ("sessions", "archived_sessions")):
        return thread_id
    return None


def _acquire_run_lease(app_server: Any) -> None:
    acquire_run = getattr(app_server, "acquire_run", None)
    if callable(acquire_run):
        acquire_run()


async def _release_run_lease(app_server: Any) -> None:
    release_run = getattr(app_server, "release_run", None)
    if callable(release_run):
        await release_run()


async def _request_running_app_server(app_server: Any, method: str, params: dict[str, Any]) -> dict[str, Any]:
    if not bool(getattr(app_server, "is_running", False)):
        raise AppError("app_server_not_running", "Codex app-server is not running.", 503)
    request_if_running = getattr(app_server, "request_if_running", None)
    if callable(request_if_running):
        return await request_if_running(method, params)
    return await app_server.request(method, params)


class AppServerRunService:
    def __init__(self, projects: ProjectService, threads: AppServerThreadService, messages: MessageService, app_server: AppServerClient, max_concurrent_runs: int, settings: AppServerRuntimeSettings, db: Database | None = None, dynamic_tools: CodexLiteDynamicTools | None = None, usage_tracking: UsageTrackingService | None = None) -> None:
        self.projects = projects
        self.threads = threads
        self.chats = threads.chats
        self.messages = messages
        self.app_server = app_server
        self.max_concurrent_runs = max_concurrent_runs
        self.settings = settings
        self.db = db
        self.dynamic_tools = dynamic_tools
        self.usage_tracking = usage_tracking
        self.runs: dict[str, AppServerActiveRun] = {}
        self.events = EventHub(db)
        self._runtime_reconcile_locks: dict[str, asyncio.Lock] = {}
        # app-server accepts multiple active turns, but its thread preparation
        # RPCs are not safe to overlap.  Serialize only the preparation through
        # turn/start per provider; the turns themselves continue concurrently.
        self._provider_turn_start_locks: dict[str, asyncio.Lock] = {}
        self._starting_chats: set[str] = set()
        self._deleting_chats: set[str] = set()
        self._submission_tasks: dict[str, asyncio.Task] = {}
        self._watcher_tasks: set[asyncio.Task] = set()
        self._cancel_requested_submissions: set[str] = set()
        self._untracked_threads: dict[str, dict[str, Any]] = {}
        self._subagent_archive_tasks: dict[str, asyncio.Task] = {}
        self.subagent_archive_listener = None

    def _schedule_finished_subagents(self, run_id: str, app_server: Any, run: AppServerActiveRun, item: dict[str, Any]) -> None:
        completed = _finished_subagents(item, run.thread_id)
        if not completed or run.provider not in {"openai", *WINDOWS_PROVIDERS}:
            return
        chat = self.chats.get_chat_row_by_id(run.chat_id)
        for thread_id in completed:
            inserted = self.chats.db.execute(
                """INSERT OR IGNORE INTO subagent_archive_queue
                   (thread_id, project_id, parent_thread_id, parent_chat_id, provider) VALUES (?, ?, ?, ?, ?)""",
                (thread_id, chat["project_id"], run.thread_id, run.chat_id, run.provider),
            )
            if not inserted.rowcount or thread_id in self._subagent_archive_tasks:
                continue
            self._start_subagent_archive(app_server, run, thread_id, run_id)

    def _start_subagent_archive(self, app_server: Any, run: AppServerActiveRun, thread_id: str, run_id: str = "") -> None:
        task = asyncio.create_task(self._archive_finished_subagent(app_server, run, thread_id, run_id))
        self._subagent_archive_tasks[thread_id] = task
        task.add_done_callback(lambda _task, key=thread_id: self._subagent_archive_tasks.pop(key, None))

    def _recover_subagent_archive_queue(self) -> None:
        # Old explicit completion events may still be available in the local event store.
        db = self.chats.db
        rows = db.fetchall("""SELECT DISTINCT r.chat_id, r.thread_id, parent.project_id, child.codex_session_id AS child_id, e.data_json
            FROM chats child JOIN chats parent ON parent.project_id=child.project_id
            JOIN runs r ON r.chat_id=parent.id AND r.thread_id=child.parent_thread_id AND r.provider='openai'
            JOIN run_events e ON e.run_id=r.id AND e.event='progress'
            WHERE child.archived_at IS NULL AND child.parent_thread_id IS NOT NULL
              AND e.data_json LIKE '%collabAgentToolCall%'
              AND CASE WHEN json_valid(e.data_json) THEN json_extract(e.data_json, '$.method') END='item/completed'
              AND NOT EXISTS (SELECT 1 FROM subagent_archive_queue q WHERE q.thread_id=child.codex_session_id)
            ORDER BY e.created_at DESC LIMIT 2000""")
        for row in rows:
            try:
                item = json.loads(json.loads(row["data_json"])["details"])["item"]
            except (TypeError, KeyError, ValueError):
                continue
            if row["child_id"] in _finished_subagents(item, row["thread_id"]):
                db.execute("INSERT OR IGNORE INTO subagent_archive_queue (thread_id, project_id, parent_thread_id, parent_chat_id, provider) VALUES (?, ?, ?, ?, 'openai')",
                           (row["child_id"], row["project_id"], row["thread_id"], row["chat_id"]))

    async def reconcile_subagent_archives(self) -> None:
        db = self.chats.db
        for provider in ("openai", *sorted(WINDOWS_PROVIDERS)):
            rows = db.fetchall("""SELECT * FROM subagent_archive_queue WHERE done=0 AND provider=?
                AND next_check_at<=? ORDER BY next_check_at, thread_id LIMIT 8""", (provider, int(time.time())))
            if not rows:
                continue
            client = _app_server_for_provider(self.app_server, provider)
            if not client.is_running:
                continue
            for row in rows:
                if row["thread_id"] not in self._subagent_archive_tasks:
                    run = AppServerActiveRun(row["parent_thread_id"], "", row["parent_chat_id"], provider=provider)
                    self._start_subagent_archive(client, run, row["thread_id"])

    async def retry_subagent_archives(self) -> None:
        try:
            recovery = asyncio.create_task(asyncio.to_thread(self._recover_subagent_archive_queue))
            try:
                await asyncio.shield(recovery)
            except asyncio.CancelledError:
                # Let the local DB read finish before lifespan closes the database.
                await asyncio.gather(recovery, return_exceptions=True)
                raise
        except Exception:
            logging.getLogger(__name__).exception("Could not recover completed subagents")
        while True:
            await self.reconcile_subagent_archives()
            await asyncio.sleep(30)

    async def _archive_finished_subagent(self, app_server: Any, run: AppServerActiveRun, thread_id: str, run_id: str = "") -> None:
        db = self.chats.db
        queued = db.fetchone("SELECT * FROM subagent_archive_queue WHERE thread_id=?", (thread_id,))
        if queued and queued["done"]:
            return
        db.execute("UPDATE subagent_archive_queue SET next_check_at=? WHERE thread_id=?", (int(time.time()) + 120, thread_id))
        _acquire_run_lease(app_server)
        try:
            project_id = queued["project_id"] if queued else str(self.chats.get_chat_row_by_id(run.chat_id)["project_id"])
            project = self.projects.get_project_row(project_id)
            if run.provider in WINDOWS_PROVIDERS:
                response = await app_server.request_if_running("thread/read", {"threadId": thread_id, "includeTurns": False})
                child = response.get("thread")
                if not isinstance(child, dict) or child.get("id") != thread_id or child.get("parentThreadId") != run.thread_id or _native_guardian(child):
                    return
                if not _native_thread_has_cwd(child, str(project["path"]), self.projects.config.wsl_distro_name):
                    return
                archived = False
            else:
                state_service = self.threads.transcripts.codex_state
                if state_service is None:
                    return
                metadata = await asyncio.to_thread(state_service.list_threads)
                child = next((thread for thread in metadata if thread.id == thread_id), None)
                if child is None or child.parent_thread_id != run.thread_id or getattr(child, "hidden", False):
                    return
                if child.path != Path(project["path"]).resolve():
                    return
                archived = child.archived
            async with self.threads._archive_operation_lock, self._provider_turn_start_locks.setdefault(run.provider, asyncio.Lock()):
                if db.fetchone("SELECT 1 FROM handoff_hidden_threads WHERE thread_id=?", (thread_id,)):
                    db.execute("UPDATE subagent_archive_queue SET done=1 WHERE thread_id=?", (thread_id,))
                    return
                if any(other.thread_id == thread_id and other.status in {"queued", "running"} for other in self.runs.values()) or db.fetchone(
                    """SELECT 1 FROM runs r JOIN chats c ON r.chat_id=c.id
                       WHERE r.status IN ('queued', 'running') AND (c.codex_session_id=? OR r.thread_id=?)""", (thread_id, thread_id),
                ):
                    return
                owners = db.fetchall("SELECT id, project_id FROM chats WHERE codex_session_id=? OR id=?", (thread_id, thread_id))
                if len(owners) > 1 or (owners and owners[0]["project_id"] != project_id):
                    return
                owner = owners[0]["id"] if owners else thread_id
                ensure_unshared_history(db, owner, thread_id, active_only=False)
                with self.threads._hold_history_chats({owner}):
                    if not archived:
                        result = await app_server.request_if_running("thread/read", {"threadId": thread_id, "includeTurns": False})
                        status = (result.get("thread") or {}).get("status") or {}
                        if status.get("type") != "idle":
                            return
                        terminals = await app_server.request_if_running("thread/backgroundTerminals/list", {"threadId": thread_id, "limit": 1})
                        if terminals.get("data") != [] or terminals.get("nextCursor"):
                            return
                        await app_server.request_if_running("thread/archive", {"threadId": thread_id})
                    self.chats.archive_confirmed_imported_chats(project_id, {thread_id})
                    db.execute("UPDATE subagent_archive_queue SET done=1 WHERE thread_id=?", (thread_id,))
                    if self.subagent_archive_listener is not None:
                        self.subagent_archive_listener()
        except Exception as exc:
            if run_id:
                await self.events.publish(run_id, "progress", {
                    "method": "subagent/archive_failed", "summary": f"サブエージェントのアーカイブに失敗しました: {exc}",
                })
            else:
                logging.getLogger(__name__).warning("Pending subagent archive failed: %s", exc)
        finally:
            await _release_run_lease(app_server)

    async def start_handoff_preview(self, project_id: str, chat_id: str, request_id: str | None = None) -> dict:
        execution = self.chats.get_windows_execution(chat_id)
        if execution and execution["enabled"]:
            return await self.submit_message(
                project_id, chat_id, PREVIEW_PROMPT, request_id=request_id,
                requested_model=windows_model_for_choice(execution["model"]), requested_effort=execution["reasoningEffort"],
                handoff_preview=True, remember_execution=False,
            )
        return await self.submit_message(project_id, chat_id, PREVIEW_PROMPT, request_id=request_id, handoff_preview=True)

    async def delete_chat_permanently(self, project_id: str, chat_id: str) -> dict:
        async with self._runtime_reconcile_locks.setdefault(chat_id, asyncio.Lock()):
            self.chats.get_chat_row(project_id, chat_id)
            if chat_id in self._starting_chats or chat_id in self._deleting_chats or any(
                run.chat_id == chat_id and run.status in {"queued", "running"} for run in self.runs.values()
            ):
                raise AppError("chat_busy", "チャットの処理が実行中です。完了後に再試行してください。", 409)
            self._deleting_chats.add(chat_id)
        try:
            return await self.threads.delete_chat_permanently(project_id, chat_id)
        finally:
            self._deleting_chats.discard(chat_id)

    async def confirm_handoff(self, project_id: str, chat_id: str, preview_run_id: str, action: str, request_id: str | None = None) -> dict:
        if action not in {"archive", "delete"}:
            raise AppError("validation_error", "古い履歴の扱いを選択してください。", 400)
        self.chats.get_chat_row(project_id, chat_id)
        preview = self.chats.db.fetchone("SELECT accepted_model, accepted_reasoning_effort FROM runs WHERE id=? AND chat_id=?", (preview_run_id, chat_id)) or {}
        model = preview.get("accepted_model")
        native = model_provider_for_model(model or "") in WINDOWS_PROVIDERS
        return await self.submit_message(
            project_id, chat_id, "", request_id=request_id, handoff_confirmation=(preview_run_id, action),
            requested_model=model if native else None,
            requested_effort=preview.get("accepted_reasoning_effort") if native else None,
            remember_execution=False,
        )

    async def submit_message(
        self, project_id: str, chat_id: str, content: str, attachments: list[dict[str, Any]] | None = None,
        request_id: str | None = None, *, requested_model: str | None = None, requested_effort: str | None = None, handoff_preview: bool = False, handoff_confirmation: tuple[str, str] | None = None, remember_execution: bool = True,
    ) -> dict:
        """Save acceptance immediately; execution is owned by the daemon."""
        project = self.projects.get_project_row(project_id)
        chat = self.chats.get_chat_row(project_id, chat_id)
        payload = [project_id, chat_id, content, _receipt_attachments(attachments)]
        if requested_model is not None:
            payload.append({"model": requested_model})
        if requested_effort is not None:
            payload.append({"reasoningEffort": requested_effort})
        if handoff_preview or handoff_confirmation is not None:
            payload.extend([handoff_preview, handoff_confirmation])
        payload_hash = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if request_id is not None:
            if not request_id or len(request_id) > 200:
                raise AppError("invalid_request_id", "Invalid submission request ID.", 400)
            if self.chats.db.fetchone("SELECT 1 FROM opencode_steer_attempts WHERE request_id = ?", (request_id,)):
                raise AppError("opencode_steer_unconfirmed", "追加指示は受付確認中です。同じ指示を新規送信しません。", 409)
            receipt = self.chats.db.fetchone("SELECT * FROM submission_receipts WHERE request_id = ?", (request_id,))
            if receipt is not None:
                if receipt["payload_hash"] != payload_hash:
                    raise AppError("request_id_conflict", "Request ID was already used for different content.", 409)
                return {"messageId": receipt["message_id"], "runId": receipt["run_id"], "createdAt": receipt["created_at"], "status": self.get_run(str(receipt["run_id"]))["status"], "eventSequence": 0}
        if chat_id in self._deleting_chats or chat_id in self.threads.history_operation_chats:
            raise AppError("chat_deleting", "チャットを削除中です。", 409)
        if chat.get("archived_at") is not None or not bool(chat.get("can_continue", 1)):
            raise AppError("chat_read_only", str(chat.get("continue_disabled_reason") or "This chat is read-only."), 409)
        if chat_id in self._starting_chats or any(r.chat_id == chat_id and r.status in {"queued", "running"} for r in self.runs.values()):
            raise AppError("run_already_active_in_chat", "Another run is already active in this chat.", 409)
        if sum(r.status in {"queued", "running"} for r in self.runs.values()) >= self.max_concurrent_runs:
            raise AppError("run_already_active", "Another run is already active.", 409)
        settings = self.threads.settings_for_chat(project_id, chat_id)
        if requested_model is not None and requested_model != settings.model:
            settings = replace(settings, model=requested_model, reasoning_effort="")
        if requested_effort is not None:
            settings = replace(settings, reasoning_effort=requested_effort)
        _validate_api_model(settings.model)
        provider = model_provider_for_model(settings.model)
        if provider in WINDOWS_PROVIDERS:
            require_windows_working_directory(str(project["path"]), self.projects.config.wsl_distro_name)
            # Check installation before persisting a run or a user message.
            _app_server_for_provider(self.app_server, provider).validate_native_launch()
        if (handoff_preview or handoff_confirmation is not None) and model_provider_for_model(settings.model) == OPENCODE_PROVIDER:
            raise AppError("opencode_handoff_not_supported", "OpenCodeでは履歴の置き換えを実行しません。通常送信で会話を引き継げます。", 409)
        run_id = new_id("run")
        handoff = None
        with self.chats.db.transaction():
            if remember_execution and requested_effort is not None and provider in WINDOWS_PROVIDERS:
                choice = settings.model if provider == WINDOWS_OPENAI_API_PROVIDER else codex_model(settings.model)
                self.chats.set_windows_execution(chat_id, True, choice, settings.reasoning_effort, only_if_missing=True)
            if handoff_confirmation is not None:
                handoff = confirmed_handoff(self.chats, chat_id, *handoff_confirmation)
                content = handoff.instruction
            self._insert_run_row(run_id, chat_id, settings.model, settings.reasoning_effort)
            if handoff_preview or handoff is not None:
                self.chats.db.execute("INSERT INTO handoff_runs VALUES (?, ?)", (run_id, "confirm" if handoff else "preview"))
            message = self.messages.insert_message(chat_id, "user", _content_with_attachment_summary(content, attachments or []), run_id=run_id, kind="instruction", attachments=attachments)
            if request_id is not None:
                self.chats.db.execute("INSERT INTO submission_receipts(request_id, payload_hash, run_id, message_id, created_at) VALUES (?, ?, ?, ?, ?)", (request_id, payload_hash, run_id, message["id"], message["createdAt"]))
        # Admission has no await before this reservation. Slow provider requests
        # never hold the admission path for other chats.
        self._starting_chats.add(chat_id)
        self.runs[run_id] = AppServerActiveRun("", "", chat_id, provider=model_provider_for_model(settings.model), status="queued")
        self._submission_tasks[run_id] = asyncio.create_task(self._execute_submission(run_id, project_id, chat_id, content, attachments, project, chat, message, settings, handoff, handoff_preview))
        return {"messageId": message["id"], "runId": run_id, "status": "queued", "createdAt": message["createdAt"], "eventSequence": 0}

    async def _execute_submission(self, run_id: str, project_id: str, chat_id: str, content: str, attachments: list[dict[str, Any]] | None, project: dict, chat: dict, message: dict, settings: AppServerRuntimeSettings, handoff: Handoff | None = None, handoff_preview: bool = False) -> None:
        try:
            await self.events.publish(run_id, "status", {"status": "queued", "messageId": message["id"], "createdAt": message["createdAt"]})
            await self._start_message_run_reserved(project_id, chat_id, content, attachments, project, chat, run_id, message, settings, handoff, handoff_preview)
            if chat.get("resume_on_start") and chat.get("resume_run_id"):
                self.chats.clear_resume_on_start(chat_id, run_id=str(chat["resume_run_id"]))
        except (Exception, asyncio.CancelledError) as exc:
            run = self.runs[run_id]
            run.status = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
            run.error = "Daemon stopped while the submission was starting." if isinstance(exc, asyncio.CancelledError) else str(exc)
            run.finished_at = utc_now()
            self._finish_run_row(run_id, run.status, run.error, "submission_start_failed")
            await self.events.publish(run_id, "error", {"status": run.status, "message": run.error, "code": getattr(exc, "code", "submission_start_failed")})
        else:
            if run_id in self._cancel_requested_submissions:
                try:
                    await self.cancel_run(run_id)
                except Exception as exc:
                    # An interrupt failure must not retire a still-live watcher.
                    self.runs[run_id].error = str(exc)
                    await self.events.publish(run_id, "progress", {"method": "turn/interrupt", "summary": str(exc)})
        finally:
            self._starting_chats.discard(chat_id)
            self._submission_tasks.pop(run_id, None)
            self._cancel_requested_submissions.discard(run_id)

    async def close_submissions(self) -> None:
        tasks = list(self._submission_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # A task cancelled before its first instruction never enters finally.
        for run_id in list(self._submission_tasks):
            run = self.runs[run_id]
            run.status = "cancelled"
            run.error = "Daemon stopped before the submission started."
            run.finished_at = utc_now()
            self._finish_run_row(run_id, run.status, run.error, "submission_cancelled")
            await self.events.publish(run_id, "error", {"status": run.status, "message": run.error, "code": "submission_cancelled"})
            self._starting_chats.discard(run.chat_id)
            self._submission_tasks.pop(run_id, None)
            self._cancel_requested_submissions.discard(run_id)

    async def close_watchers(self) -> None:
        tasks = [*self._watcher_tasks, *self._subagent_archive_tasks.values()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _start_watcher(self, run_id: str, notification_queue: asyncio.Queue[AppServerNotification], app_server: Any) -> None:
        task = asyncio.create_task(self._watch_run(run_id, notification_queue, app_server))
        self._watcher_tasks.add(task)
        task.add_done_callback(self._watcher_tasks.discard)

    async def start_message_run(self, project_id: str, chat_id: str, content: str, attachments: list[dict[str, Any]] | None = None) -> dict:
        project = self.projects.get_project_row(project_id)
        async with self._runtime_reconcile_locks.setdefault(chat_id, asyncio.Lock()):
            chat = self.chats.get_chat_row(project_id, chat_id)
            if chat_id in self._deleting_chats or chat_id in self.threads.history_operation_chats:
                raise AppError("chat_deleting", "チャットを削除中です。", 409)
            if not bool(chat.get("can_continue", 1)):
                raise AppError("chat_read_only", str(chat.get("continue_disabled_reason") or "This imported Codex history cannot be continued by Codex Lite."), 409)
            active_count = sum(1 for run in self.runs.values() if run.status == "running")
            if active_count + len(self._starting_chats) >= self.max_concurrent_runs:
                raise AppError("run_already_active", "Another run is already active.", 409)
            if chat_id in self._starting_chats or any(run.chat_id == chat_id and run.status == "running" for run in self.runs.values()):
                raise AppError("run_already_active_in_chat", "Another run is already active in this chat.", 409)
            self._starting_chats.add(chat_id)
        try:
            return await self._start_message_run_reserved(project_id, chat_id, content, attachments, project, chat)
        finally:
            async with self._runtime_reconcile_locks.setdefault(chat_id, asyncio.Lock()):
                self._starting_chats.discard(chat_id)

    async def _start_message_run_reserved(
        self,
        project_id: str,
        chat_id: str,
        content: str,
        attachments: list[dict[str, Any]] | None,
        project: dict[str, Any],
        chat: dict[str, Any],
        accepted_run_id: str | None = None,
        accepted_message: dict | None = None,
        accepted_settings: AppServerRuntimeSettings | None = None,
        handoff: Handoff | None = None,
        handoff_preview: bool = False,
    ) -> dict:
        run_id = accepted_run_id or new_id("run")
        run_settings = accepted_settings or self.threads.settings_for_chat(project_id, chat_id)
        _validate_api_model(run_settings.model)
        provider = model_provider_for_model(run_settings.model)
        app_server = _app_server_for_provider(self.app_server, provider)
        # A combination is considered recently used when a chat message is
        # actually sent, regardless of whether the user changed the dropdown
        # immediately beforehand.
        if provider not in WINDOWS_PROVIDERS:
            self.chats.record_model_reasoning_choice(run_settings.model, run_settings.reasoning_effort)
        prior_context = ""
        provider_rows_before = self.chats.list_provider_threads(project_id, chat_id)
        last_provider = _latest_provider([row for row in provider_rows_before if row.get("history_initialized")])
        has_api_history = any(row["provider"] in EXACT_HISTORY_PROVIDERS for row in provider_rows_before)
        if handoff is None and (has_api_history or provider in EXACT_HISTORY_PROVIDERS) and last_provider != provider:
            prior_context = await self.threads.context_for_auth_switch(project_id, chat_id, provider, (accepted_message or {}).get("id", ""))
        elif handoff is None and provider not in EXACT_HISTORY_PROVIDERS:
            prior_context = await self.threads.context_for_provider(
                project_id, chat_id, provider, exclude_content=content,
                exclude_message_id=accepted_message.get("id") if accepted_message else None,
            )
        if accepted_run_id is None:
            self._insert_run_row(run_id, chat_id, run_settings.model, run_settings.reasoning_effort)
        try:
            user_message = accepted_message if accepted_message is not None else self.messages.insert_message(chat_id, "user", _content_with_attachment_summary(content, attachments or []), run_id=run_id, kind="instruction", attachments=attachments)
        except Exception as exc:
            self._finish_run_row(run_id, "failed", str(exc), "user_message_store_failed")
            raise
        _acquire_run_lease(app_server)
        try:
            await app_server.ensure_started()
        except (Exception, asyncio.CancelledError) as exc:
            await _release_run_lease(app_server)
            self._finish_run_row(run_id, "failed", str(exc), "app_server_start_failed")
            raise
        notification_queue: asyncio.Queue[AppServerNotification] | None = None
        thread_id: str | None = None
        try:
            async with self._provider_turn_start_locks.setdefault(provider, asyncio.Lock()):
                if provider in WINDOWS_PROVIDERS:
                    run_settings = await _resolve_windows_model_settings(app_server, run_settings)
                if handoff is None:
                    provider_thread = await self.threads.ensure_provider_thread(project_id, chat_id, project["path"], run_settings)
                else:
                    new_thread_id = await self.threads.start_provider_thread(
                        app_server, provider, project["path"], run_settings, chat["title"], handoff_staging=True,
                    )
                    provider_thread = {"thread_id": new_thread_id, "history_initialized": True}
                input_items = self._build_provider_input(provider, content, attachments)
                if prior_context and (not bool(provider_thread.get("history_initialized")) or (last_provider is not None and last_provider != provider)):
                    input_items[0]["text"] = _provider_context_prompt(prior_context, str(input_items[0].get("text") or ""))
                candidate_thread_ids = [str(provider_thread["thread_id"])]
                legacy_id = chat.get("codex_session_id")
                internal_ids = {str(row["thread_id"]) for row in provider_rows_before if row["provider"] != "openai"}
                if handoff is None and provider == "openai" and legacy_id and str(legacy_id) not in {*candidate_thread_ids, *internal_ids}:
                    candidate_thread_ids.append(str(legacy_id))
                notification_queue = app_server.subscribe_queue(candidate_thread_ids[0])
                response = None
                thread_id = candidate_thread_ids[0]
                last_thread_not_found: AppError | None = None
                for candidate_thread_id in candidate_thread_ids:
                    try:
                        app_server.bind_queue(notification_queue, candidate_thread_id)
                        response = await self._start_turn(app_server, candidate_thread_id, project["path"], input_items, run_settings)
                        thread_id = candidate_thread_id
                        break
                    except AppError as exc:
                        if not _is_thread_not_found(exc):
                            raise
                        last_thread_not_found = exc
                if response is None:
                    raise AppError(
                        "thread_not_found",
                        "Codex thread was not found by app-server. No replacement session was created.",
                        404,
                    ) from last_thread_not_found
                if handoff is not None:
                    if not _turn_id_from_response(response):
                        raise AppError("app_server_error", "新しい履歴への送信を確認できませんでした。", 502)
                else:
                    if thread_id != str(provider_thread["thread_id"]):
                        self.chats.upsert_provider_thread(project_id, chat_id, provider, thread_id, history_initialized=bool(provider_thread.get("history_initialized")))
                    self.chats.upsert_provider_thread(project_id, chat_id, provider, thread_id, history_initialized=True)
        except (Exception, asyncio.CancelledError) as exc:
            if notification_queue is not None:
                app_server.unsubscribe_queue(notification_queue)
            try:
                if thread_id:
                    await self._release_unused_thread(app_server, provider, thread_id)
            finally:
                await _release_run_lease(app_server)
            self._finish_run_row(run_id, "failed", str(exc))
            raise
        turn_id = _turn_id_from_response(response)
        if not turn_id or notification_queue is None:
            if notification_queue is not None:
                app_server.unsubscribe_queue(notification_queue)
            try:
                if thread_id:
                    await self._release_unused_thread(app_server, provider, thread_id)
            finally:
                await _release_run_lease(app_server)
            self._finish_run_row(run_id, "failed", "turn/start did not return a turn id.")
            raise AppError("app_server_error", "turn/start did not return a turn id.", 502)
        app_server.bind_queue(notification_queue, thread_id, turn_id)
        self.runs[run_id] = AppServerActiveRun(
            thread_id,
            turn_id,
            chat_id,
            provider=provider,
            started_at=utc_now(),
            notification_queue=notification_queue,
            handoff=handoff,
            handoff_preview=handoff_preview,
            settings=run_settings,
        )
        self._start_run_row(run_id, thread_id, turn_id, provider)
        await self.events.publish(run_id, "status", {"status": "running"})
        self._start_watcher(run_id, notification_queue, app_server)
        return {"messageId": user_message["id"], "runId": run_id}

    def _switch_handoff(self, project_id: str, chat_id: str, run_id: str, provider: str, thread_id: str, handoff: Handoff) -> None:
        with self.threads.history.lock(chat_id):
            switch_history(self.chats, project_id, chat_id, run_id, provider, thread_id, handoff)

    async def _finish_handoff_cleanup(self, run_id: str, chat_id: str) -> None:
        db = self.chats.db
        rows = self.threads.handoff_cleanup_rows(run_id)
        for row in rows:
            try:
                if row["action"] == "delete":
                    await self.events.publish(run_id, "progress", {"method": "thread/delete", "summary": "古い履歴の削除を待っています。"})
                    await self.threads.delete_native_history(
                        row["provider"], row["thread_id"], (row["transcript_path"], row["provider_path"]),
                    )
                else:
                    client = _app_server_for_provider(self.app_server, row["provider"])
                    await client.request("thread/archive", {"threadId": row["thread_id"]})
            except Exception as exc:
                db.execute(
                    "UPDATE handoff_cleanup SET error=? WHERE run_id=? AND provider=? AND thread_id=?",
                    (str(exc), run_id, row["provider"], row["thread_id"]),
                )
                if isinstance(exc, AppError) and exc.code == "app_server_timeout" and row["action"] == "delete":
                    message = "新しい履歴に切り替えました。古い履歴の削除の完了を確認できませんでした。診断タブの「アーカイブ済み履歴」で確認できます。"
                else:
                    message = f"新しい履歴に切り替えました。古い履歴の処理に失敗しました。{exc}"
                self.messages.insert_message(chat_id, "assistant", message, run_id=run_id, kind="work")
            else:
                db.execute(
                    "UPDATE handoff_cleanup SET completed_at=? WHERE run_id=? AND provider=? AND thread_id=?",
                    (utc_now(), run_id, row["provider"], row["thread_id"]),
                )
        remove_deleted_handoff_archive(db, run_id)

    def _build_provider_input(self, provider: str, content: str, attachments: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        return _build_turn_input(content, attachments or [], include_file_paths=provider != OPENCODE_PROVIDER,
                                 windows_distro=self.projects.config.wsl_distro_name if provider in WINDOWS_PROVIDERS else None)

    async def _start_turn(self, app_server: Any, thread_id: str, project_path: str, input_items: list[dict[str, Any]], settings: AppServerRuntimeSettings, *, opencode_message_id: str | None = None) -> dict:
        if model_provider_for_model(settings.model) == OPENCODE_PROVIDER:
            await _apply_codex_lite_thread_settings(app_server, thread_id, settings)
            params = {"threadId": thread_id, "cwd": project_path, "input": input_items}
            if opencode_message_id is not None:
                params["messageId"] = opencode_message_id
            return await app_server.request("turn/start", params)
        try:
            await _apply_codex_lite_thread_settings(app_server, thread_id, settings)
        except AppError as exc:
            if not _is_thread_not_found(exc):
                raise
            await self._ensure_thread_loaded(app_server, thread_id, settings)
            await _apply_codex_lite_thread_settings(app_server, thread_id, settings)
        try:
            return await app_server.request(
                "turn/start",
                {
                    "threadId": thread_id,
                    "cwd": project_path,
                    "input": input_items,
                },
            )
        except AppError as exc:
            if not _is_thread_not_found(exc):
                raise
            await self._ensure_thread_loaded(app_server, thread_id, settings)
            return await app_server.request(
                "turn/start",
                {
                    "threadId": thread_id,
                    "cwd": project_path,
                    "input": input_items,
                },
            )

    async def _ensure_thread_loaded(self, app_server: Any, thread_id: str, settings: AppServerRuntimeSettings) -> None:
        response = await app_server.request("thread/read", {"threadId": thread_id})
        thread = response.get("thread") or {}
        status = thread.get("status") if isinstance(thread, dict) else {}
        if isinstance(status, dict) and status.get("type") == "notLoaded":
            # The daemon already persists visible history. Returning every
            # turn can produce one JSON line hundreds of MiB long and kill
            # only the stdout reader while leaving Codex itself alive.
            resume_params: dict[str, Any] = {"threadId": thread_id, "excludeTurns": True}
            if codex_model(settings.model):
                resume_params["model"] = codex_model(settings.model)
                provider = model_provider_for_model(settings.model)
                if provider == DEEPSEEK_PROVIDER:
                    resume_params["modelProvider"] = provider
            _add_dynamic_tools(resume_params, self.dynamic_tools)
            await app_server.request("thread/resume", resume_params, timeout=120)

    def get_run(self, run_id: str) -> dict:
        run = self.runs.get(run_id)
        if run is None:
            row = self.db.fetchone("SELECT * FROM runs WHERE id = ?", (run_id,)) if self.db is not None else None
            if row is None:
                raise AppError("run_not_found", "Run was not found.", 404)
            return _stored_run_out(row) | {"eventSequence": self.events.current_sequence(run_id)}
        return _run_out(run_id, run) | {"eventSequence": self.events.current_sequence(run_id)}

    def list_run_diagnostics(self) -> list[dict[str, Any]]:
        return [
            {
                "id": run_id,
                "chatId": run.chat_id,
                "threadId": run.thread_id,
                "turnId": run.turn_id,
                "provider": run.provider,
                "status": run.status,
                "startedAt": run.started_at,
                "finishedAt": run.finished_at,
                "error": run.error,
                "reconnectCount": run.reconnect_count,
                "lastReconnectAt": run.last_reconnect_at,
                "lastReconnectMessage": run.last_reconnect_message,
                "watcherAlive": run.watcher_alive,
                "lastNotificationAt": run.last_notification_at,
                "lastNotificationMethod": run.last_notification_method,
                "lastReconcileAt": run.last_reconcile_at,
                "lastThreadStatus": run.last_thread_status,
                "lastReconcileError": run.last_reconcile_error,
                "terminalReason": run.terminal_reason,
                "revision": run.revision,
                "adopted": run.adopted,
                "pendingApprovals": [
                    {
                        "requestId": request_id,
                        "method": approval["method"],
                        "itemId": approval.get("itemId"),
                    }
                    for request_id, approval in run.pending_approvals.items()
                ],
            }
            for run_id, run in self.runs.items()
        ]

    def list_active_runs(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for run_id, run in self.runs.items():
            if run.status not in {"queued", "running"}:
                continue
            chat = self.chats.db.fetchone("SELECT project_id FROM chats WHERE id = ?", (run.chat_id,))
            result.append(
                _run_out(run_id, run)
                | {
                    "eventSequence": self.events.current_sequence(run_id),
                    "projectId": str(chat.get("project_id") or "") if chat else "",
                }
            )
        return result

    async def reconcile_chat_runtime(self, project_id: str, chat_id: str) -> None:
        async with self._runtime_reconcile_locks.setdefault(chat_id, asyncio.Lock()):
            self.projects.get_project_row(project_id)
            self.chats.get_chat_row(project_id, chat_id)
            if chat_id in self._starting_chats or chat_id in self._deleting_chats or chat_id in self.threads.history_operation_chats:
                return
            for provider_thread in self.chats.list_provider_threads(project_id, chat_id):
                provider = str(provider_thread["provider"])
                thread_id = str(provider_thread["thread_id"])
                if any(run.status == "running" and run.thread_id == thread_id and run.provider == provider for run in self.runs.values()):
                    self._untracked_threads.pop(f"{provider}:{thread_id}", None)
                    continue
                if any(run.status == "running" and run.chat_id == chat_id for run in self.runs.values()):
                    continue
                app_server = _app_server_for_provider(self.app_server, provider)
                if not bool(getattr(app_server, "is_running", False)):
                    continue
                notification_queue = app_server.subscribe_queue(thread_id)
                adopted_run_id: str | None = None
                lease_acquired = False
                try:
                    response = await _request_running_app_server(app_server, "thread/read", {"threadId": thread_id})
                    thread = response.get("thread") or {}
                    status = thread.get("status") if isinstance(thread, dict) else None
                    status_type = status.get("type") if isinstance(status, dict) else None
                    if status_type != "active":
                        self._untracked_threads.pop(f"{provider}:{thread_id}", None)
                        continue
                    turns_response = await _request_running_app_server(
                        app_server,
                        "thread/turns/list",
                        {
                            "threadId": thread_id,
                            "limit": 1,
                            "sortDirection": "desc",
                            "itemsView": "notLoaded",
                        },
                    )
                    turns = turns_response.get("data") or []
                    turn = turns[0] if isinstance(turns, list) and turns and isinstance(turns[0], dict) else {}
                    turn_id = str(turn.get("id") or "")
                    turn_status = str(turn.get("status") or "")
                    if not turn_id or turn_status != "inProgress":
                        self._untracked_threads[f"{provider}:{thread_id}"] = {
                            "chatId": chat_id,
                            "provider": provider,
                            "threadId": thread_id,
                            "threadStatus": status_type,
                            "turnStatus": turn_status or None,
                            "detectedAt": utc_now(),
                            "error": "active thread did not expose an in-progress turn",
                        }
                        continue
                    app_server.bind_queue(notification_queue, thread_id, turn_id)
                    run_id = new_id("run")
                    adopted_run_id = run_id
                    self._insert_run_row(run_id, chat_id)
                    run = AppServerActiveRun(
                        thread_id,
                        turn_id,
                        chat_id,
                        provider=provider,
                        started_at=utc_now(),
                        adopted=True,
                        notification_queue=notification_queue,
                    )
                    self._start_run_row(run_id, thread_id, turn_id, provider, adopted=True)
                    _acquire_run_lease(app_server)
                    lease_acquired = True
                    self.runs[run_id] = run
                    self._untracked_threads.pop(f"{provider}:{thread_id}", None)
                    await self.events.publish(run_id, "status", {"status": "running", "recovered": True})
                    await self.events.publish(
                        run_id,
                        "progress",
                        {
                            "method": "app_server/run_adopted",
                            "summary": "app-serverで継続中の実行を再検出し、途中経過の追跡を再開しました。",
                        },
                    )
                    self._start_watcher(run_id, notification_queue, app_server)
                    notification_queue = None
                except Exception as exc:
                    if adopted_run_id is not None:
                        failed_run = self.runs.pop(adopted_run_id, None)
                        self._finish_run_row(adopted_run_id, "failed", str(exc), "run_adoption_failed")
                        if lease_acquired:
                            await _release_run_lease(app_server)
                        if failed_run is not None:
                            failed_run.lease_released = True
                    self._untracked_threads[f"{provider}:{thread_id}"] = {
                        "chatId": chat_id,
                        "provider": provider,
                        "threadId": thread_id,
                        "detectedAt": utc_now(),
                        "error": str(exc),
                    }
                finally:
                    if notification_queue is not None:
                        app_server.unsubscribe_queue(notification_queue)

    def list_untracked_threads(self) -> list[dict[str, Any]]:
        return list(self._untracked_threads.values())

    async def flush_events(self) -> None:
        await self.events.flush()

    def event_diagnostics(self) -> dict[str, Any]:
        return self.events.diagnostics()

    def list_recent_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        live = {item["id"]: item for item in self.list_run_diagnostics()}
        if self.db is None:
            return list(live.values())[-limit:]
        rows = self.db.fetchall(
            "SELECT * FROM runs ORDER BY COALESCE(started_at, finished_at, '') DESC LIMIT ?",
            (limit,),
        )
        result: list[dict[str, Any]] = []
        for row in rows:
            run_id = str(row["id"])
            if run_id in live:
                result.append(live[run_id])
                continue
            result.append(
                {
                    "id": run_id,
                    "chatId": row["chat_id"],
                    "threadId": row.get("thread_id"),
                    "turnId": row.get("turn_id"),
                    "provider": row.get("provider"),
                    "status": row["status"],
                    "startedAt": row["started_at"],
                    "finishedAt": row["finished_at"],
                    "error": row["error"],
                    "watcherAlive": row.get("watcher_state") == "watching",
                    "lastNotificationAt": row.get("last_event_at"),
                    "lastNotificationMethod": row.get("last_event_method"),
                    "lastReconcileAt": row.get("last_reconcile_at"),
                    "lastThreadStatus": row.get("last_thread_status"),
                    "lastReconcileError": row.get("last_reconcile_error"),
                    "terminalReason": row.get("terminal_reason"),
                    "revision": row.get("revision") or 0,
                    "adopted": bool(row.get("adopted")),
                }
            )
        return result

    def _insert_run_row(self, run_id: str, chat_id: str, accepted_model: str | None = None, accepted_reasoning_effort: str | None = None) -> None:
        if self.db is None:
            return
        self.db.execute(
            "INSERT INTO runs(id, chat_id, status, watcher_state, accepted_model, accepted_reasoning_effort) VALUES (?, ?, 'queued', 'starting', ?, ?)",
            (run_id, chat_id, accepted_model, accepted_reasoning_effort),
        )

    def _start_run_row(self, run_id: str, thread_id: str, turn_id: str, provider: str, adopted: bool = False) -> None:
        if self.db is None:
            return
        self.db.execute(
            "UPDATE runs SET status = 'running', started_at = ?, provider = ?, thread_id = ?, turn_id = ?, watcher_state = 'starting', adopted = ?, revision = revision + 1 WHERE id = ?",
            (utc_now(), provider, thread_id, turn_id, int(adopted), run_id),
        )

    def _record_run_activity(self, run_id: str, run: AppServerActiveRun, force: bool = False) -> None:
        if self.db is None:
            return
        now = time.monotonic()
        if not force and now - run.last_persisted_at_monotonic < 1.0:
            return
        run.last_persisted_at_monotonic = now
        self.db.execute(
            "UPDATE runs SET last_event_at = ?, last_event_method = ?, last_reconcile_at = ?, watcher_state = ?, terminal_reason = ?, last_thread_status = ?, last_reconcile_error = ?, revision = ? WHERE id = ?",
            (
                run.last_notification_at or run.last_reconcile_at,
                run.last_notification_method,
                run.last_reconcile_at,
                "watching" if run.watcher_alive else "stopped",
                run.terminal_reason,
                run.last_thread_status,
                run.last_reconcile_error,
                run.revision,
                run_id,
            ),
        )

    def _finish_run_row(self, run_id: str, status: str, error: str | None = None, reason: str | None = None) -> None:
        if self.db is None:
            return
        self.db.execute(
            "UPDATE runs SET status = ?, exit_code = ?, finished_at = ?, error = ?, watcher_state = 'stopped', terminal_reason = ?, revision = revision + 1 WHERE id = ?",
            (status, 0 if status == "succeeded" else None, utc_now(), error, reason, run_id),
        )
        if status == "succeeded":
            run = self.db.fetchone("SELECT chat_id FROM runs WHERE id = ?", (run_id,))
            if run is not None:
                self.chats.clear_resume_on_start(str(run["chat_id"]), run_id=run_id)

    async def cancel_run(self, run_id: str) -> dict:
        run = self.runs.get(run_id)
        if run is None:
            raise AppError("cancel_failed", "Run is not active.", 409)
        async with run.approval_control_lock:
            return await self._cancel_run_reserved(run_id, run)

    async def _cancel_run_reserved(self, run_id: str, run: AppServerActiveRun) -> dict:
        if run.status == "queued":
            self._cancel_requested_submissions.add(run_id)
            await self.events.publish(run_id, "status", {"status": "queued", "cancelRequested": True})
            return _run_out(run_id, run)
        if run.status != "running":
            return _run_out(run_id, run)
        async with run.steer_lock:
            if run.overload_retry_waiting:
                run.overload_retry_cancel.set()
                await self._finish_cancelled_run(run_id, run)
                return _run_out(run_id, run)
        app_server = _app_server_for_provider(self.app_server, run.provider)
        try:
            await app_server.request("turn/interrupt", {"threadId": run.thread_id, "turnId": run.turn_id})
        except AppError as exc:
            await self.events.publish(run_id, "progress", {"method": "turn/interrupt", "summary": exc.message})
            if _is_no_active_turn(exc):
                await self._finish_cancelled_run(run_id, run)
                return _run_out(run_id, run)
            raise
        try:
            await self._wait_for_thread_idle(app_server, run.thread_id)
        except asyncio.TimeoutError as exc:
            raise AppError(
                "cancel_pending",
                "Codex is still stopping the active turn. Please wait before starting the next turn.",
                409,
            ) from exc
        if run.status == "running":
            await self._finish_cancelled_run(run_id, run)
        return _run_out(run_id, run)

    async def _finish_cancelled_run(self, run_id: str, run: AppServerActiveRun) -> None:
        run.status = "cancelled"
        run.finished_at = utc_now()
        run.terminal_reason = "cancelled"
        run.revision += 1
        self.chats.touch_provider_thread(run.chat_id, run.provider)
        self._finish_run_row(run_id, run.status, reason=run.terminal_reason)
        await self._release_run_lease(run)
        await self.events.publish(run_id, "done", {"status": "cancelled", "exitCode": None})

    async def _wait_for_thread_idle(self, app_server: Any, thread_id: str) -> None:
        deadline = time.monotonic() + CANCEL_IDLE_WAIT_SECONDS
        while time.monotonic() < deadline:
            response = await app_server.request("thread/read", {"threadId": thread_id})
            thread = response.get("thread") or {}
            status = thread.get("status") if isinstance(thread, dict) else None
            status_type = status.get("type") if isinstance(status, dict) else None
            if status_type in {"idle", "notLoaded", "systemError"}:
                return
            await asyncio.sleep(CANCEL_IDLE_POLL_SECONDS)
        raise asyncio.TimeoutError

    async def submit_followup(self, run_id: str, content: str, attachments: list[dict[str, Any]] | None = None, request_id: str | None = None, *, requested_model: str | None = None, require_explicit_api: bool = False, requested_effort: str | None = None) -> dict:
        """Choose the acceptance path from authoritative state, not UI state.

        This is admission-time dispatch, not retrying a failed provider request.
        Hold the same lock as steering while deciding whether the run is over.
        """
        live = self.runs.get(run_id)
        if live is not None:
            async with live.steer_lock:
                return await self._submit_followup_reserved(run_id, content, attachments, request_id, requested_model, require_explicit_api, requested_effort)
        return await self._submit_followup_reserved(run_id, content, attachments, request_id, requested_model, require_explicit_api, requested_effort)

    async def _submit_followup_reserved(self, run_id: str, content: str, attachments: list[dict[str, Any]] | None, request_id: str | None, requested_model: str | None = None, require_explicit_api: bool = False, requested_effort: str | None = None) -> dict:
        previous = self.get_run(run_id)
        chat_id = str(previous["chatId"])
        chat = self.chats.get_chat_row_by_id(chat_id)
        project_id = str(chat["project_id"])
        # Receipt identity is retained even when the original run has finished
        # or been evicted. Never turn an acknowledged steer into another send.
        if request_id is not None:
            receipt = self.chats.db.fetchone("SELECT * FROM submission_receipts WHERE request_id = ?", (request_id,))
            if receipt is not None:
                send_payload = [project_id, chat_id, content, _receipt_attachments(attachments)]
                if requested_model is not None:
                    send_payload.append({"model": requested_model})
                if requested_effort is not None:
                    send_payload.append({"reasoningEffort": requested_effort})
                hashes = {
                    hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                    for payload in (["steer", run_id, content, _receipt_attachments(attachments)], send_payload)
                }
                if receipt["payload_hash"] not in hashes:
                    raise AppError("request_id_conflict", "Request ID was already used for different content.", 409)
                return self.get_run(str(receipt["run_id"])) | {"runId": receipt["run_id"], "messageId": receipt["message_id"], "createdAt": receipt["created_at"]}
            recovered = await self._check_opencode_steer_attempt(run_id, content, attachments, request_id)
            if recovered is not None:
                return recovered | {"runId": run_id}
        if previous["status"] == "running":
            if live := self.runs.get(run_id):
                explicit_provider = model_provider_for_model(requested_model) if requested_model is not None else None
                if require_explicit_api and live.provider in WINDOWS_PROVIDERS:
                    raise AppError("windows_runtime_unsupported", "Windows実行の試作への追加指示はローカル送信専用です。", 422)
                if explicit_provider is not None and explicit_provider != live.provider and WINDOWS_PROVIDERS & {explicit_provider, live.provider}:
                    raise AppError("run_already_active_in_chat", "実行中は実行環境を切り替えられません。", 409)
            result = await self._steer_run_reserved(run_id, content, attachments, request_id)
            return result | {"runId": run_id}
        if previous["status"] not in {"succeeded", "failed", "cancelled"}:
            raise AppError("run_already_active_in_chat", "The previous run is still starting.", 409)
        if require_explicit_api and requested_model is None and model_provider_for_model(self.threads.settings_for_chat(project_id, chat_id).model) in EXACT_HISTORY_PROVIDERS:
            raise AppError("remote_api_model_required", "Webでプロバイダとモデルを確認してから送信してください。", 409)
        accepted = await self.submit_message(project_id, chat_id, content, attachments, request_id, requested_model=requested_model, requested_effort=requested_effort)
        return self.get_run(accepted["runId"]) | accepted

    async def steer_run(self, run_id: str, content: str, attachments: list[dict[str, Any]] | None = None, request_id: str | None = None) -> dict:
        run = self.runs.get(run_id)
        if run is None:
            raise AppError("steer_failed", "Run is not active.", 409)
        async with run.steer_lock:
            return await self._steer_run_reserved(run_id, content, attachments, request_id)

    async def _steer_run_reserved(self, run_id: str, content: str, attachments: list[dict[str, Any]] | None, request_id: str | None) -> dict:
        run = self.runs.get(run_id)
        if run is None:
            raise AppError("steer_failed", "Run is not active.", 409)
        payload_hash = _steer_payload_hash(run_id, content, attachments)
        if request_id is not None:
            if not request_id or len(request_id) > 200:
                raise AppError("invalid_request_id", "Invalid submission request ID.", 400)
            receipt = self.chats.db.fetchone("SELECT * FROM submission_receipts WHERE request_id = ?", (request_id,))
            if receipt is not None:
                if receipt["payload_hash"] != payload_hash:
                    raise AppError("request_id_conflict", "Request ID was already used for different content.", 409)
                return _run_out(run_id, run) | {"messageId": receipt["message_id"], "createdAt": receipt["created_at"]}
            recovered = await self._check_opencode_steer_attempt(run_id, content, attachments, request_id)
            if recovered is not None:
                return recovered
        if run.status != "running":
            raise AppError("steer_run_finished", "Run has already finished.", 409)
        if run.handoff is not None or run.handoff_preview:
            raise AppError("handoff_in_progress", "引き継ぎの処理が終わってから指示を送ってください。", 409)
        if run.overload_retry_waiting:
            raise AppError("overload_retry_waiting", "混雑のため再試行待ちです。再開後に追加指示を送ってください。", 409)
        clean_content = content.strip()
        if not clean_content:
            raise AppError("validation_error", "Steer content must not be empty.", 400)
        input_items = self._build_provider_input(run.provider, clean_content, attachments)
        accepted_at = utc_now()
        app_server = _app_server_for_provider(self.app_server, run.provider)
        chat_row = self.chats.get_chat_row_by_id(run.chat_id)
        run_settings = run.settings or self.threads.settings_for_chat(str(chat_row["project_id"]), run.chat_id)
        if run.provider not in WINDOWS_PROVIDERS:
            self.chats.record_model_reasoning_choice(run_settings.model, run_settings.reasoning_effort)
        if run.provider == OPENCODE_PROVIDER:
            request_id = request_id or new_id("steer")
            self.chats.db.execute(
                "INSERT INTO opencode_steer_attempts(request_id, payload_hash, run_id, content, attachments_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (request_id, payload_hash, run_id, clean_content, json.dumps(attachments or [], ensure_ascii=False), accepted_at),
            )
        # Pause notification handling across the turn/steer completion race.
        # If the previous turn has just finished, steer falls back to a new
        # turn and the same watcher must move to that turn without losing its
        # first notifications.
        run.replacing_idle_turn = True
        run.instruction_revision += 1
        try:
            try:
                await self.events.publish(run_id, "progress", {"method": "turn/steer", "summary": "sending additional instructions"})
                await app_server.request(
                    "turn/steer",
                    {
                        "threadId": run.thread_id,
                        "expectedTurnId": run.turn_id,
                        "input": input_items,
                        **({"messageId": _opencode_inbox_id(request_id)} if run.provider == OPENCODE_PROVIDER and request_id else {}),
                    },
                )
            except AppError as exc:
                no_active_turn = _is_no_active_turn(exc)
                if run.provider == OPENCODE_PROVIDER and exc.code in {"opencode_attachment", "opencode_request_failed", "opencode_busy", "thread_not_found"} and exc.status_code < 500:
                    self.chats.db.execute("DELETE FROM opencode_steer_attempts WHERE request_id = ?", (request_id,))
                await self.events.publish(run_id, "progress", {"method": "turn/steer", "summary": exc.message})
                if not no_active_turn:
                    raise
                if run.notification_queue is None:
                    raise AppError("app_server_error", "Run notification queue is not available.", 502)
                project_id = str(chat_row["project_id"])
                project = self.projects.get_project_row(project_id)
                try:
                    # Receive the whole thread while turn/start is in flight;
                    # app-server can emit the new turn's first notifications
                    # before returning its turn id.
                    app_server.bind_queue(run.notification_queue, run.thread_id)
                    if run.provider == OPENCODE_PROVIDER and request_id:
                        response = await self._start_turn(app_server, run.thread_id, str(project["path"]), input_items, run_settings, opencode_message_id=_opencode_inbox_id(request_id))
                    else:
                        response = await self._start_turn(app_server, run.thread_id, str(project["path"]), input_items, run_settings)
                    turn_id = _turn_id_from_response(response)
                    if not turn_id:
                        raise AppError("app_server_error", "turn/start did not return a turn id.", 502)
                    run.turn_id = turn_id
                    app_server.bind_queue(run.notification_queue, run.thread_id, turn_id)
                    run.revision += 1
                    if self.db is not None:
                        self.db.execute(
                            "UPDATE runs SET turn_id = ?, revision = ? WHERE id = ?",
                            (turn_id, run.revision, run_id),
                        )
                except Exception as start_exc:
                    if run.provider == OPENCODE_PROVIDER and isinstance(start_exc, AppError) and start_exc.status_code < 500:
                        self.chats.db.execute("DELETE FROM opencode_steer_attempts WHERE request_id = ?", (request_id,))
                    run.status = "failed"
                    run.error = str(start_exc)
                    run.finished_at = utc_now()
                    run.terminal_reason = "replacement_turn_start_failed"
                    run.revision += 1
                    self._finish_run_row(run_id, run.status, run.error, run.terminal_reason)
                    await self.events.publish(run_id, "error", {"code": "app_server_error", "message": run.error})
                    raise
                await self.events.publish(
                    run_id,
                    "progress",
                    {
                        "method": "turn/start",
                        "summary": "The previous turn had already completed; the instruction was started as the next turn.",
                    },
                )
            result = await self._record_steer(run_id, run.chat_id, clean_content, attachments, request_id, payload_hash, accepted_at)
            await self.events.publish(run_id, "progress", {"method": "turn/steer", "summary": "additional instructions sent"})
            return result
        finally:
            run.replacing_idle_turn = False

    async def _check_opencode_steer_attempt(self, run_id: str, content: str, attachments: list[dict[str, Any]] | None, request_id: str) -> dict | None:
        attempt = self.chats.db.fetchone("SELECT * FROM opencode_steer_attempts WHERE request_id = ?", (request_id,))
        if attempt is None:
            return None
        if attempt["run_id"] != run_id or attempt["payload_hash"] != _steer_payload_hash(run_id, content, attachments):
            raise AppError("request_id_conflict", "Request ID was already used for different content.", 409)
        return await self._resolve_opencode_steer_attempt(attempt)

    async def recover_opencode_submission_receipt(self, chat_id: str, request_id: str) -> None:
        attempt = self.chats.db.fetchone("""SELECT a.* FROM opencode_steer_attempts a JOIN runs r ON r.id = a.run_id
            WHERE a.request_id = ? AND r.chat_id = ?""", (request_id, chat_id))
        if attempt is not None:
            try:
                await self._resolve_opencode_steer_attempt(attempt)
            except AppError as exc:
                if exc.code != "opencode_steer_unconfirmed":
                    raise

    async def _resolve_opencode_steer_attempt(self, attempt: dict) -> dict:
        run_id, request_id = str(attempt["run_id"]), str(attempt["request_id"])
        previous = self.get_run(run_id)
        server = _app_server_for_provider(self.app_server, OPENCODE_PROVIDER)
        confirmed = await server.request("opencode/steer-receipt", {"threadId": previous["threadId"], "messageId": _opencode_inbox_id(request_id)})
        if not confirmed.get("accepted"):
            raise AppError("opencode_steer_unconfirmed", "OpenCodeで追加指示の受付を確認できません。二重送信を防ぐため自動再送しません。", 409)
        return await self._record_steer(run_id, str(previous["chatId"]), str(attempt["content"]), json.loads(attempt["attachments_json"]), request_id, str(attempt["payload_hash"]), str(attempt["created_at"]))

    async def _record_steer(self, run_id: str, chat_id: str, content: str, attachments: list[dict[str, Any]] | None, request_id: str | None, payload_hash: str, accepted_at: str) -> dict:
        with self.chats.db.transaction():
            if request_id is not None:
                receipt = self.chats.db.fetchone("SELECT * FROM submission_receipts WHERE request_id = ?", (request_id,))
                if receipt is not None:
                    if receipt["payload_hash"] != payload_hash:
                        raise AppError("request_id_conflict", "Request ID was already used for different content.", 409)
                    return self.get_run(run_id) | {"messageId": receipt["message_id"], "createdAt": receipt["created_at"]}
            user_message = self.messages.insert_message(
                chat_id, "user", _content_with_attachment_summary(content, attachments or []),
                run_id=run_id, kind="instruction", created_at=accepted_at, attachments=attachments,
            )
            if request_id is not None:
                self.chats.db.execute("INSERT INTO submission_receipts(request_id, payload_hash, run_id, message_id, created_at) VALUES (?, ?, ?, ?, ?)", (request_id, payload_hash, run_id, user_message["id"], accepted_at))
                self.chats.db.execute("DELETE FROM opencode_steer_attempts WHERE request_id = ?", (request_id,))
        await self.events.publish(run_id, "instructions", {"messages": [user_message | {"requestId": request_id}]})
        return self.get_run(run_id) | {"messageId": user_message["id"], "createdAt": user_message["createdAt"]}

    async def resolve_approval(self, run_id: str, request_id: str, decision: str) -> dict:
        run = self.runs.get(run_id)
        if run is None:
            raise AppError("approval_failed", "Run is not active.", 409)
        async with run.approval_control_lock:
            return await self._resolve_approval_reserved(run_id, run, request_id, decision)

    async def _resolve_approval_reserved(self, run_id: str, run: AppServerActiveRun, request_id: str, decision: str) -> dict:
        if run.status != "running":
            raise AppError("approval_failed", "Run is not active.", 409)
        approval = run.pending_approvals.get(request_id)
        if approval is None:
            raise AppError("approval_not_found", "Approval request was not found or was already resolved.", 404)
        if decision not in APPROVAL_DECISIONS:
            raise AppError("validation_error", "Approval decision is invalid.", 400)
        if decision == "acceptAlways" and (run.provider != OPENCODE_PROVIDER or not approval.get("savePatterns")):
            raise AppError("approval_decision_unavailable", "この要求ではプロジェクトに許可を保存できません。", 400)
        available = approval.get("availableDecisions")
        if isinstance(available, list) and available and decision not in available:
            raise AppError("approval_decision_unavailable", "That approval decision is not available for this request.", 400)
        app_server = _app_server_for_provider(self.app_server, run.provider)
        responder = getattr(app_server, "respond_server_request", None)
        if not callable(responder):
            raise AppError("approval_not_supported", "The app-server client cannot answer approval requests.", 500)
        await responder(approval["rawRequestId"], {"decision": decision})
        run.pending_approvals.pop(request_id, None)
        await self.events.publish(
            run_id,
            "progress",
            {
                "method": "approval/resolved",
                "requestId": request_id,
                "summary": _approval_decision_summary(decision),
            },
        )
        return self.get_run(run_id)

    async def stream_events(self, run_id: str, after_sequence: int | None = None) -> AsyncIterator[str]:
        # Canonical instructions precede every output replay, including reconnects
        # that resume after the original acceptance event. This is not a journal
        # event and must not advance the replay cursor.
        self.get_run(run_id)
        instructions = await asyncio.to_thread(self.messages.list_run_instructions, run_id)
        if instructions:
            snapshot = {"messages": instructions, "occurredAt": instructions[-1]["createdAt"]}
            yield f"event: instructions\ndata: {json.dumps(snapshot, ensure_ascii=False)}\n\n"
        if run_id not in self.runs:
            row = self.db.fetchone("SELECT * FROM runs WHERE id = ?", (run_id,)) if self.db is not None else None
            if row is None:
                raise AppError("run_not_found", "Run was not found.", 404)
            terminal_seen = False
            sequence = after_sequence or 0
            for item in self.events.iter_replay_history(run_id, after_sequence=after_sequence):
                sequence = max(sequence, int(item["sequence"]))
                terminal_seen = terminal_seen or item["event"] in {"done", "error"}
                yield f"id: {item['sequence']}\nevent: {item['event']}\ndata: {json.dumps(item['data'], ensure_ascii=False)}\n\n"
            if not terminal_seen:
                status = str(row["status"])
                event = "done" if status in {"succeeded", "cancelled"} else "error"
                data = {"status": status, "message": row.get("error"), "recovered": True,
                        "runId": run_id, "eventSequence": sequence + 1,
                        "occurredAt": row.get("finished_at") or row.get("started_at")}
                yield f"id: {sequence + 1}\nevent: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            return
        async for item in self.events.subscribe(run_id, after_sequence=after_sequence):
            yield f"id: {item['sequence']}\nevent: {item['event']}\ndata: {json.dumps(item['data'], ensure_ascii=False)}\n\n"

    async def _watch_run(self, run_id: str, notification_queue: asyncio.Queue[AppServerNotification], app_server: Any) -> None:
        run = self.runs[run_id]
        run.watcher_alive = True
        run.revision += 1
        self._record_run_activity(run_id, run, force=True)
        agent_message_parts_by_item: dict[str, list[str]] = {}
        completed_agent_message_ids: set[str] = set()
        agent_message_phases: dict[str, str] = {}
        pending_agent_message_parts: dict[str, list[str]] = {}
        reasoning_buffers: dict[tuple[str, str], list[str]] = {}
        reasoning_buffered_chars = 0
        last_reasoning_flush = time.monotonic()
        last_state_reconcile = time.monotonic()
        overload_error: dict[str, Any] | None = None
        overload_retries = 0

        async def flush_reasoning_progress() -> None:
            nonlocal last_reasoning_flush, reasoning_buffered_chars
            if not reasoning_buffers:
                last_reasoning_flush = time.monotonic()
                return
            pending = list(reasoning_buffers.items())
            reasoning_buffers.clear()
            reasoning_buffered_chars = 0
            for (method, item_id), parts in pending:
                delta = "".join(parts)
                if not delta:
                    continue
                await self.events.publish(
                    run_id,
                    "progress",
                    {
                        "method": method,
                        "summary": method,
                        "details": json.dumps(
                            {"itemId": item_id, "delta": delta},
                            ensure_ascii=False,
                        ),
                    },
                )
            last_reasoning_flush = time.monotonic()

        async def publish_agent_output(item_id: str, delta: str, phase: str) -> None:
            if not delta:
                return
            if item_id:
                agent_message_parts_by_item.setdefault(item_id, []).append(delta)
            await self.events.publish(
                run_id,
                "output",
                {
                    "stream": "stdout",
                    "text": delta,
                    "messageId": item_id,
                    "phase": phase,
                },
            )

        async def flush_pending_agent_output(item_id: str, phase: str) -> None:
            parts = pending_agent_message_parts.pop(item_id, None)
            if parts:
                await publish_agent_output(item_id, "".join(parts), phase)

        async def flush_all_pending_agent_output() -> None:
            for item_id in list(pending_agent_message_parts):
                await flush_pending_agent_output(item_id, agent_message_phases.get(item_id, ""))

        async def publish_completed_agent_message(item_id: str, phase: str) -> None:
            if not item_id or item_id in completed_agent_message_ids:
                return
            content = "".join(agent_message_parts_by_item.get(item_id, []))
            if not content.strip():
                return
            completed_agent_message_ids.add(item_id)
            # Every completed visible assistant item is a distinct message.
            # A steered turn can contain more than one final_answer item, so
            # keeping only the last one would erase the answer emitted before
            # the additional user instruction.
            if not run.adopted and phase in {"commentary", "final_answer"}:
                kind = "work" if phase == "commentary" else "conclusion"
                self.messages.insert_message(run.chat_id, "assistant", content, run_id=run_id, kind=kind)

        async def complete_all_agent_messages() -> None:
            await flush_all_pending_agent_output()
            for item_id in list(agent_message_parts_by_item):
                await publish_completed_agent_message(item_id, agent_message_phases.get(item_id, ""))

        async def publish_raw_agent_output(raw_item: dict[str, Any], phase: str) -> str:
            raw_item_id = _raw_agent_message_item_id(raw_item)
            raw_text = _raw_agent_message_text(raw_item)
            if not raw_text:
                return ""
            for pending_item_id, parts in list(pending_agent_message_parts.items()):
                pending_text = "".join(parts)
                if not pending_text.startswith(raw_text):
                    continue
                remaining = pending_text[len(raw_text):]
                if remaining:
                    pending_agent_message_parts[pending_item_id] = [remaining]
                else:
                    pending_agent_message_parts.pop(pending_item_id, None)
                output_item_id = raw_item_id or f"{pending_item_id}-raw-{len(agent_message_phases) + 1}"
                agent_message_phases[output_item_id] = phase
                await publish_agent_output(output_item_id, raw_text, phase)
                return output_item_id
            return ""

        try:
            while True:
                if run.status != "running":
                    return
                try:
                    notification = await asyncio.wait_for(
                        notification_queue.get(),
                        timeout=REASONING_PROGRESS_BATCH_SECONDS,
                    )
                except asyncio.TimeoutError:
                    await flush_reasoning_progress()
                    now = time.monotonic()
                    if now - last_state_reconcile >= RUN_STATE_RECONCILE_SECONDS:
                        last_state_reconcile = now
                        run.last_reconcile_at = utc_now()
                        run.revision += 1
                        try:
                            reconcile_instruction_revision = run.instruction_revision
                            response = await app_server.request("thread/read", {"threadId": run.thread_id})
                            thread = response.get("thread") or {}
                            status = thread.get("status") if isinstance(thread, dict) else None
                            status_type = status.get("type") if isinstance(status, dict) else None
                            run.last_thread_status = str(status_type or "unknown")
                        except Exception as exc:
                            # A transient status probe failure must not detach the
                            # watcher while app-server may still be processing.
                            run.last_reconcile_error = str(exc)
                            self._record_run_activity(run_id, run, force=True)
                            await self.events.publish(
                                run_id,
                                "progress",
                                {
                                    "method": "app_server/state_reconcile_failed",
                                    "summary": "app-serverの実行状態を再確認できません。監視を継続します。",
                                },
                            )
                            continue
                        self._record_run_activity(run_id, run, force=True)
                        if status_type == "idle" and not run.replacing_idle_turn:
                            # thread/read can report idle after app-server has
                            # queued the final deltas and turn/completed, but
                            # before this watcher has consumed them.
                            await asyncio.sleep(IDLE_RECONCILE_NOTIFICATION_GRACE_SECONDS)
                            async with run.steer_lock:
                                if not notification_queue.empty() or run.instruction_revision != reconcile_instruction_revision:
                                    continue
                                if overload_error is not None:
                                    run.status = "failed"
                                    run.error = str(overload_error)
                                    run.finished_at = utc_now()
                                    run.terminal_reason = "overload_completion_missing"
                                    self._finish_run_row(run_id, run.status, run.error, run.terminal_reason)
                                    await self.events.publish(run_id, "error", {"code": "server_overloaded", "message": run.error})
                                    return
                                await complete_all_agent_messages()
                                if run.handoff is not None:
                                    raise AppError("handoff_completion_unverified", "新しい履歴での完了を確認できませんでした。古い履歴は維持しました。", 502)
                                run.status = "succeeded"
                                run.finished_at = utc_now()
                                run.terminal_reason = "thread_idle_reconciled"
                                run.revision += 1
                                self.chats.touch_provider_thread(run.chat_id, run.provider)
                                self._finish_run_row(run_id, run.status, reason=run.terminal_reason)
                                await self.events.publish(run_id, "done", {"status": run.status, "exitCode": 0})
                                return
                    continue
                while run.replacing_idle_turn and run.status == "running":
                    await asyncio.sleep(0.01)
                if run.status != "running":
                    return
                if notification.method == "app_server/exited":
                    await flush_reasoning_progress()
                    await flush_all_pending_agent_output()
                    run.status = "failed"
                    run.error = str(notification.params.get("message") or "Codex app-server exited.")
                    run.finished_at = utc_now()
                    run.terminal_reason = "app_server_exited"
                    run.revision += 1
                    self.chats.touch_provider_thread(run.chat_id, run.provider)
                    self._finish_run_row(run_id, run.status, run.error, run.terminal_reason)
                    await self.events.publish(run_id, "error", {"code": "app_server_closed", "message": run.error})
                    return
                if notification.method == "serverRequest/resolved" and notification.params.get("threadId") == run.thread_id:
                    resolved_id = str(notification.params.get("requestId") or "")
                    if resolved_id:
                        run.pending_approvals.pop(resolved_id, None)
                    await self.events.publish(
                        run_id,
                        "progress",
                        {
                            "method": notification.method,
                            "requestId": resolved_id,
                            "summary": "承認要求が解決されました",
                        },
                    )
                    continue
                if notification.method == "opencode/usage" and run.provider == OPENCODE_PROVIDER:
                    samples = notification.params.get("samples")
                    if self.usage_tracking is not None and notification.params.get("threadId") == run.thread_id and isinstance(samples, list):
                        try:
                            self.usage_tracking.record_opencode_usage(run.chat_id, run.thread_id, samples)
                        except sqlite3.Error:
                            logging.getLogger(__name__).exception("Could not record OpenCode project usage")
                    continue
                if not _notification_matches(notification, run):
                    continue
                if notification.method == "item/completed" and isinstance(notification.params.get("item"), dict):
                    self._schedule_finished_subagents(run_id, app_server, run, notification.params["item"])
                run.last_notification_at = utc_now()
                run.last_notification_method = notification.method
                run.revision += 1
                self._record_run_activity(run_id, run)
                if run.status != "running":
                    return
                if notification.method == "thread/tokenUsage/updated":
                    if self.usage_tracking is not None:
                        self.usage_tracking.record_thread_usage(
                            run_id=run_id,
                            chat_id=run.chat_id,
                            provider=run.provider,
                            thread_id=run.thread_id,
                            turn_id=str(notification.params.get("turnId") or run.turn_id),
                            token_usage=notification.params.get("tokenUsage"),
                            recorded_at=run.last_notification_at,
                        )
                    continue
                if notification.method == "turn/completed" and run.replacing_idle_turn:
                    continue
                compaction_item = notification.params.get("item")
                if notification.method == "thread/compacted" or (
                    notification.method == "item/completed"
                    and isinstance(compaction_item, dict)
                    and compaction_item.get("type") == "contextCompaction"
                ):
                    await flush_reasoning_progress()
                    await self.events.flush()
                    self.threads.history.retention.record_compaction(run.chat_id, utc_now())
                if SERVER_REQUEST_ID_KEY in notification.params:
                    raw_request_id = notification.params[SERVER_REQUEST_ID_KEY]
                    request_id = str(raw_request_id)
                    if notification.method == "item/tool/call" and self.dynamic_tools is not None:
                        tool = str(notification.params.get("tool") or "")
                        if run.handoff is not None or (run.handoff_preview and tool != LIST_AUTOMATIONS_TOOL):
                            await app_server.respond_server_request(raw_request_id, {
                                "success": False,
                                "contentItems": [{"type": "inputText", "text": "引き継ぎ中は設定を変更できません。"}],
                            })
                            continue
                        execution = await self.dynamic_tools.execute(
                            tool,
                            notification.params.get("arguments"),
                            run.chat_id,
                            run.thread_id,
                            app_server,
                        )
                        await app_server.respond_server_request(raw_request_id, execution.response)
                        await self.events.publish(
                            run_id,
                            "progress",
                            {
                                "method": f"item/tool/call/{notification.params.get('tool') or 'unknown'}",
                                "summary": execution.summary,
                            },
                        )
                        continue
                    if notification.method not in APPROVAL_REQUEST_METHODS:
                        rejecter = getattr(app_server, "reject_server_request", None)
                        message = f"Unsupported app-server request: {notification.method}"
                        if callable(rejecter):
                            await rejecter(raw_request_id, message)
                        run.status = "failed"
                        run.error = message
                        run.finished_at = utc_now()
                        run.terminal_reason = "unsupported_server_request"
                        run.revision += 1
                        self.chats.touch_provider_thread(run.chat_id, run.provider)
                        self._finish_run_row(run_id, run.status, run.error, run.terminal_reason)
                        await self.events.publish(run_id, "error", {"code": "unsupported_server_request", "message": message})
                        return
                    approval = {
                        "rawRequestId": raw_request_id,
                        "method": notification.method,
                        "itemId": notification.params.get("itemId"),
                        "availableDecisions": notification.params.get("availableDecisions"),
                        "savePatterns": notification.params.get("savePatterns"),
                        "reason": notification.params.get("reason"),
                        "command": _approval_command(notification.params.get("command")),
                        "cwd": notification.params.get("cwd"),
                    }
                    run.pending_approvals[request_id] = approval
                    await self.events.publish(
                        run_id,
                        "approval",
                        {
                            "requestId": request_id,
                            "method": notification.method,
                            "provider": run.provider,
                            "itemId": notification.params.get("itemId"),
                            "reason": notification.params.get("reason"),
                            "command": _approval_command(notification.params.get("command")),
                            "cwd": notification.params.get("cwd"),
                            "availableDecisions": notification.params.get("availableDecisions"),
                            "savePatterns": notification.params.get("savePatterns"),
                            "networkApprovalContext": notification.params.get("networkApprovalContext"),
                        },
                    )
                    continue
                if _is_reasoning_delta_notification(notification):
                    delta = _reasoning_delta(notification)
                    if delta:
                        key = (notification.method, _reasoning_item_id(notification))
                        reasoning_buffers.setdefault(key, []).append(delta)
                        reasoning_buffered_chars += len(delta)
                    if (
                        time.monotonic() - last_reasoning_flush >= REASONING_PROGRESS_BATCH_SECONDS
                        or reasoning_buffered_chars >= REASONING_PROGRESS_MAX_BATCH_CHARS
                    ):
                        await flush_reasoning_progress()
                    continue
                await flush_reasoning_progress()
                raw_item = _raw_agent_message_item(notification)
                if raw_item is not None:
                    phase = _raw_agent_message_phase(raw_item)
                    if phase:
                        completed_item_id = await publish_raw_agent_output(raw_item, phase)
                        if completed_item_id:
                            await publish_completed_agent_message(completed_item_id, phase)
                    continue
                agent_item = _agent_message_item(notification)
                if agent_item is not None:
                    item_id = _agent_message_item_id(agent_item)
                    phase = _agent_message_phase(agent_item)
                    # Some OpenAI-compatible providers stream several raw
                    # assistant messages through one aggregate agentMessage
                    # item.  A phase first seen on item/completed therefore
                    # must not classify and flush the whole aggregate buffer;
                    # rawResponseItem/completed supplies the real boundaries.
                    if (
                        notification.method == "item/completed"
                        and item_id in pending_agent_message_parts
                    ):
                        continue
                    if item_id and phase:
                        agent_message_phases[item_id] = phase
                        await flush_pending_agent_output(item_id, phase)
                        if notification.method == "item/completed":
                            completed_text = agent_item.get("text")
                            if (
                                isinstance(completed_text, str)
                                and completed_text
                                and not agent_message_parts_by_item.get(item_id)
                            ):
                                await publish_agent_output(item_id, completed_text, phase)
                            await publish_completed_agent_message(item_id, phase)
                    if phase:
                        boundary = "completed" if notification.method == "item/completed" else "started"
                        await self.events.publish(
                            run_id,
                            "progress",
                            {
                                "method": f"item/agentMessage/{boundary}",
                                "summary": "agentMessage",
                                "messageId": item_id,
                                "phase": phase,
                            },
                        )
                        continue
                if notification.method == "item/agentMessage/delta":
                    delta = str(notification.params.get("delta") or "")
                    item_id = _agent_message_delta_item_id(notification)
                    phase = agent_message_phases.get(item_id, "")
                    if phase:
                        await publish_agent_output(item_id, delta, phase)
                    elif item_id:
                        pending_agent_message_parts.setdefault(item_id, []).append(delta)
                    else:
                        await publish_agent_output("", delta, "")
                elif notification.method.startswith("item/agentMessage"):
                    await self.events.publish(
                        run_id,
                        "progress",
                        {
                            "method": notification.method,
                            "summary": _notification_summary(notification),
                            "details": _notification_details(notification),
                        },
                    )
                elif notification.method.startswith("item/") or notification.method in {
                    "exec_command_begin",
                    "exec_command_output_delta",
                    "exec_command_end",
                    "mcp_tool_call_begin",
                    "mcp_tool_call_end",
                    "apply_patch_begin",
                    "apply_patch_updated",
                    "apply_patch_end",
                    "thread/settings/applied",
                }:
                    await self.events.publish(
                        run_id,
                        "progress",
                        {
                            "method": notification.method,
                            "summary": _notification_summary(notification),
                            "details": _notification_details(notification),
                        },
                    )
                elif notification.method == "turn/completed":
                    async with run.steer_lock:
                        if not _notification_matches(notification, run):
                            continue
                        turn = notification.params.get("turn") or {}
                        turn_status = str(turn.get("status") or ("unknown" if run.handoff is not None else "completed"))
                        if turn_status == "failed" and overload_error is not None and overload_retries < len(OVERLOAD_RETRY_DELAYS_SECONDS):
                            await flush_all_pending_agent_output()
                            delay = OVERLOAD_RETRY_DELAYS_SECONDS[overload_retries]
                            overload_retries += 1
                            run.overload_retry_waiting = True
                            run.overload_retry_cancel.clear()
                            await self.events.publish(run_id, "progress", {
                                "method": "app_server/overload_retry",
                                "summary": f"モデルが混雑しています。{int(delay)}秒後に再試行します（{overload_retries}/{len(OVERLOAD_RETRY_DELAYS_SECONDS)}）。",
                            })
                        else:
                            delay = None
                        if delay is None:
                            if turn_status == "completed":
                                await complete_all_agent_messages()
                                if run.handoff is not None:
                                    chat = self.chats.get_chat_row_by_id(run.chat_id)
                                    async with self.threads._archive_operation_lock:
                                        await asyncio.to_thread(
                                            self._switch_handoff, str(chat["project_id"]), run.chat_id, run_id, run.provider, run.thread_id, run.handoff,
                                        )
                                        await self._finish_handoff_cleanup(run_id, run.chat_id)
                            else:
                                await flush_all_pending_agent_output()
                            run.status = "succeeded" if turn_status == "completed" else "cancelled" if turn_status in {"cancelled", "interrupted"} else "failed"
                            run.error = str(overload_error) if overload_error is not None and run.status == "failed" else None
                            run.finished_at = utc_now()
                            run.terminal_reason = f"turn_completed:{turn_status}"
                            run.revision += 1
                            self.chats.touch_provider_thread(run.chat_id, run.provider)
                            self._finish_run_row(run_id, run.status, run.error, reason=run.terminal_reason)
                            if run.error:
                                await self.events.publish(run_id, "error", {"code": "server_overloaded", "message": run.error})
                            else:
                                payload = {"status": run.status, "exitCode": 0 if run.status == "succeeded" else None}
                                if run.status == "succeeded" and run.handoff is not None:
                                    payload["historyThreadId"] = run.thread_id
                                await self.events.publish(run_id, "done", payload)
                            return
                    try:
                        await asyncio.wait_for(run.overload_retry_cancel.wait(), timeout=delay)
                        return
                    except asyncio.TimeoutError:
                        pass
                    async with run.steer_lock:
                        if run.status != "running" or run.overload_retry_cancel.is_set():
                            return
                        chat = self.chats.get_chat_row_by_id(run.chat_id)
                        project_id = str(chat["project_id"])
                        project = self.projects.get_project_row(project_id)
                        settings = run.settings or self.threads.settings_for_chat(project_id, run.chat_id)
                        async with self._provider_turn_start_locks.setdefault(run.provider, asyncio.Lock()):
                            app_server.bind_queue(notification_queue, run.thread_id)
                            await _apply_codex_lite_thread_settings(app_server, run.thread_id, settings)
                            response = await app_server.request("turn/start", {
                                "threadId": run.thread_id,
                                "cwd": str(project["path"]),
                                "input": [{"type": "text", "text": "つづけて"}],
                            })
                            new_turn_id = _turn_id_from_response(response)
                            if not new_turn_id:
                                raise AppError("app_server_error", "Retry turn/start did not return a turn id.", 502)
                            run.turn_id = new_turn_id
                            app_server.bind_queue(notification_queue, run.thread_id, new_turn_id)
                            self._start_run_row(run_id, run.thread_id, new_turn_id, run.provider)
                        run.overload_retry_waiting = False
                        overload_error = None
                        await self.events.publish(run_id, "progress", {"method": "app_server/overload_retry_started", "summary": "混雑後の処理を再開しました。"})
                elif notification.method == "error":
                    if _is_retryable_app_server_error(notification.params):
                        summary = _retryable_error_summary(notification.params)
                        run.reconnect_count += 1
                        run.last_reconnect_at = utc_now()
                        run.last_reconnect_message = summary
                        await self.events.publish(
                            run_id,
                            "progress",
                            {
                                "method": "app_server/reconnecting",
                                "summary": summary,
                            },
                        )
                        continue
                    if _is_server_overloaded(notification.params):
                        overload_error = notification.params
                        await self.events.publish(run_id, "progress", {"method": "app_server/overloaded", "summary": "モデルが混雑しています。処理の終了を確認しています。"})
                        continue
                    run.status = "failed"
                    await flush_all_pending_agent_output()
                    run.error = str(notification.params)
                    run.finished_at = utc_now()
                    run.terminal_reason = "app_server_error"
                    run.revision += 1
                    self.chats.touch_provider_thread(run.chat_id, run.provider)
                    self._finish_run_row(run_id, run.status, run.error, run.terminal_reason)
                    await self.events.publish(run_id, "error", {"code": "app_server_error", "message": run.error})
                    return
        except Exception as exc:
            await flush_reasoning_progress()
            await flush_all_pending_agent_output()
            run.status = "failed"
            run.error = str(exc)
            run.finished_at = utc_now()
            run.terminal_reason = "watcher_exception"
            run.revision += 1
            self.chats.touch_provider_thread(run.chat_id, run.provider)
            self._finish_run_row(run_id, run.status, run.error, run.terminal_reason)
            await self.events.publish(run_id, "error", {"code": "app_server_run_failed", "message": str(exc)})
        finally:
            run.watcher_alive = False
            run.revision += 1
            self._record_run_activity(run_id, run, force=True)
            if run.status != "running":
                run.pending_approvals.clear()
            app_server.unsubscribe_queue(notification_queue)
            run.notification_queue = None
            await self._release_run_lease(run)

    async def _release_run_lease(self, run: AppServerActiveRun) -> None:
        if run.lease_released:
            return
        run.lease_released = True
        app_server = _app_server_for_provider(self.app_server, run.provider)
        try:
            await self._release_unused_thread(app_server, run.provider, run.thread_id)
        finally:
            await _release_run_lease(app_server)

    async def _release_unused_thread(self, app_server: Any, provider: str, thread_id: str) -> None:
        release_thread = getattr(app_server, "release_thread_if_unused", None)
        if callable(release_thread):
            async with self._provider_turn_start_locks.setdefault(provider, asyncio.Lock()):
                await release_thread(thread_id)


def _is_reasoning_delta_notification(notification: AppServerNotification) -> bool:
    method = notification.method
    return method.startswith("item/reasoning/") and "delta" in method.lower()


def _reasoning_delta(notification: AppServerNotification) -> str:
    value = notification.params.get("delta")
    return value if isinstance(value, str) else ""


def _reasoning_item_id(notification: AppServerNotification) -> str:
    for key in ("itemId", "item_id"):
        value = notification.params.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _agent_message_item(notification: AppServerNotification) -> dict[str, Any] | None:
    if notification.method not in {"item/started", "item/completed"}:
        return None
    item = notification.params.get("item")
    if not isinstance(item, dict) or item.get("type") != "agentMessage":
        return None
    return item


def _agent_message_item_id(item: dict[str, Any]) -> str:
    value = item.get("id")
    return value if isinstance(value, str) else ""


def _agent_message_phase(item: dict[str, Any]) -> str:
    value = item.get("phase")
    return value if value in {"commentary", "final_answer"} else ""


def _agent_message_delta_item_id(notification: AppServerNotification) -> str:
    value = notification.params.get("itemId")
    return value if isinstance(value, str) else ""


def _raw_agent_message_item(notification: AppServerNotification) -> dict[str, Any] | None:
    if notification.method != "rawResponseItem/completed":
        return None
    item = notification.params.get("item")
    if not isinstance(item, dict) or item.get("type") != "message" or item.get("role") != "assistant":
        return None
    return item


def _raw_agent_message_item_id(item: dict[str, Any]) -> str:
    value = item.get("id")
    return value if isinstance(value, str) else ""


def _raw_agent_message_phase(item: dict[str, Any]) -> str:
    value = item.get("phase")
    return value if value in {"commentary", "final_answer"} else ""


def _raw_agent_message_text(item: dict[str, Any]) -> str:
    content = item.get("content")
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for entry in content:
        if not isinstance(entry, dict):
            continue
        text = entry.get("text")
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts)


def _native_guardian(thread: dict) -> bool:
    source = thread.get("source")
    agent = source.get("subAgent") if isinstance(source, dict) else None
    return isinstance(agent, dict) and agent.get("other") == "guardian"


def _native_thread_has_cwd(thread: dict, project_path: str, distro: str) -> bool:
    cwd = thread.get("cwd")
    converted = windows_path_to_wsl(cwd, distro) if isinstance(cwd, str) else None
    try:
        return converted is not None and Path(converted).resolve() == Path(project_path).resolve()
    except (OSError, ValueError, RuntimeError):
        return False


def _finished_subagents(item: Any, parent_thread_id: str) -> list[str]:
    if not isinstance(item, dict) or item.get("type") != "collabAgentToolCall" or item.get("senderThreadId") != parent_thread_id:
        return []
    states, receivers = item.get("agentsStates"), item.get("receiverThreadIds")
    if not isinstance(states, dict) or not isinstance(receivers, list):
        return []
    return [thread_id for thread_id in receivers
            if isinstance(thread_id, str) and thread_id != parent_thread_id and isinstance(states.get(thread_id), dict)
            and states[thread_id].get("status") in {"completed", "errored", "interrupted", "shutdown"}]


def _notification_matches(notification: AppServerNotification, run: AppServerActiveRun) -> bool:
    params = notification.params
    if params.get("threadId") != run.thread_id:
        return False
    if notification.method == "turn/completed":
        turn = params.get("turn") or {}
        return turn.get("id") == run.turn_id
    return params.get("turnId") == run.turn_id


def _approval_command(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(str(part) for part in value)
    return ""


def _approval_decision_summary(decision: str) -> str:
    return {
        "accept": "今回の操作を承認しました",
        "acceptForSession": "このセッションで同種の操作を承認しました",
        "acceptAlways": "このプロジェクトに許可を保存しました",
        "decline": "操作を拒否しました",
        "cancel": "操作をキャンセルしました",
    }.get(decision, decision)


def _turn_id_from_response(response: dict[str, Any]) -> str | None:
    turn = response.get("turn")
    if isinstance(turn, dict):
        turn_id = turn.get("id")
        if isinstance(turn_id, str) and turn_id:
            return turn_id
    for key in ("turnId", "turn_id"):
        turn_id = response.get(key)
        if isinstance(turn_id, str) and turn_id:
            return turn_id
    return None


def _notification_summary(notification: AppServerNotification) -> str:
    params = notification.params
    method = notification.method
    item = params.get("item")
    if isinstance(item, dict):
        item_type = str(item.get("type") or "")
        is_completed = method.endswith("/completed") or str(item.get("status") or "") == "completed"
        if item_type == "commandExecution":
            command = _command_text(item)
            action = "コマンドを実行しました" if is_completed else "コマンドを実行中"
            return f"{action}: {_short_text(command)}" if command else action
        if item_type == "mcpToolCall":
            server = str(item.get("server") or "").strip()
            tool = str(item.get("tool") or "").strip()
            name = ".".join(part for part in (server, tool) if part)
            action = "ツールを実行しました" if is_completed else "ツールを実行中"
            return f"{action}: {_short_text(name)}" if name else action
        if item_type == "fileChange":
            return "ファイルを編集しました" if is_completed else "ファイルを編集中"
        if item_type == "imageView":
            return "画像を確認しました"
        if item_type == "autoApprovalReview":
            return "自動承認の確認が完了しました" if is_completed else "自動承認を確認中"
    file_action = _file_action(method, params)
    if file_action is not None:
        active_text, completed_text, is_active = file_action
        action = active_text if is_active else completed_text
        path = _file_path(params)
        if path:
            return f"ファイルを{action}: {_short_text(path)}"
        return f"ファイルを{action}"
    if method == "exec_command_begin":
        command = _command_text(params)
        return f"コマンドを開始しました: {_short_text(command)}" if command else "コマンドを開始しました"
    if method == "exec_command_output_delta":
        stream = _first_string(params, ("stream", "channel"))
        return f"コマンド出力: {stream}" if stream else "コマンド出力"
    if method == "exec_command_end":
        exit_code = params.get("exitCode") if "exitCode" in params else params.get("exit_code")
        if exit_code is not None:
            return f"コマンドが終了しました: exit {exit_code}"
        return "コマンドが終了しました"
    if method == "mcp_tool_call_begin":
        name = _tool_name(params)
        return f"ツールを開始しました: {name}" if name else "ツールを開始しました"
    if method == "mcp_tool_call_end":
        name = _tool_name(params)
        return f"ツールが終了しました: {name}" if name else "ツールが終了しました"
    if method.startswith("apply_patch"):
        return "ファイルを編集しています"
    for key in ("title", "status", "message", "name", "summary"):
        value = params.get(key)
        if isinstance(value, str) and value:
            return value
    if isinstance(item, dict):
        for key in ("title", "status", "name", "type"):
            value = item.get(key)
            if isinstance(value, str) and value:
                return value
    return notification.method


def _notification_details(notification: AppServerNotification) -> str:
    params = notification.params
    method = notification.method
    item = params.get("item")
    if isinstance(item, dict) and item.get("type") == "commandExecution":
        command = _command_text(item)
        workdir = _first_string(item, ("workdir", "cwd"))
        output = item.get("aggregatedOutput")
        exit_code = item.get("exitCode")
        lines: list[str] = []
        if workdir:
            lines.append(f"$ cd {workdir}")
        if command:
            lines.append(f"$ {command}")
        if exit_code is not None:
            lines.extend(["", f"exit: {exit_code}"])
        if isinstance(output, str) and output:
            lines.extend(["", _redact_sensitive(output.rstrip())])
        return "\n".join(lines).strip()
    if method == "exec_command_begin":
        command = _command_text(params)
        workdir = _first_string(params, ("workdir", "cwd"))
        lines = []
        if workdir:
            lines.append(f"$ cd {workdir}")
        if command:
            lines.append(f"$ {command}")
        return "\n".join(lines)
    if method == "exec_command_output_delta":
        return _first_string(params, ("delta", "text", "output")) or ""
    if method == "exec_command_end":
        output = _first_string(params, ("output", "text", "stdout", "stderr")) or ""
        exit_code = params.get("exitCode") if "exitCode" in params else params.get("exit_code")
        prefix = f"exit: {exit_code}" if exit_code is not None else ""
        return "\n".join(part for part in (prefix, output) if part)
    visible = {
        key: _redact_detail_value(value, key)
        for key, value in params.items()
        if key not in {"threadId", "turnId", "conversationId", "encrypted_content", "encryptedContent"}
    }
    if not visible:
        return ""
    try:
        return json.dumps(visible, ensure_ascii=False, indent=2, sort_keys=True)
    except (TypeError, ValueError):
        return _redact_sensitive(str(visible))


def _redact_detail_value(value: Any, key: str = "") -> Any:
    normalized_key = re.sub(r"[^a-z]", "", key.lower())
    if any(token in normalized_key for token in ("authorization", "apikey", "accesstoken", "refreshtoken", "idtoken", "cookie", "password", "secret", "encryptedcontent")):
        return "<redacted>"
    if isinstance(value, str):
        return _redact_sensitive(value)
    if isinstance(value, dict):
        return {child_key: _redact_detail_value(child_value, str(child_key)) for child_key, child_value in value.items()}
    if isinstance(value, list):
        return [_redact_detail_value(item) for item in value]
    return value


def _is_retryable_app_server_error(params: dict[str, Any]) -> bool:
    if params.get("willRetry") is True:
        return True
    error = params.get("error")
    if isinstance(error, dict) and error.get("willRetry") is True:
        return True
    return False


def _is_server_overloaded(params: dict[str, Any]) -> bool:
    error = params.get("error")
    return isinstance(error, dict) and error.get("codexErrorInfo") == "serverOverloaded" and params.get("willRetry") is False


def _retryable_error_summary(params: dict[str, Any]) -> str:
    message = ""
    error = params.get("error")
    if isinstance(error, dict):
        value = error.get("message")
        if isinstance(value, str):
            message = value
    if not message:
        value = params.get("message")
        if isinstance(value, str):
            message = value
    if message:
        return f"再接続待機中: {_short_text(message)}"
    return "再接続待機中"


def _first_string(data: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value:
            return _redact_sensitive(value)
        if isinstance(value, list) and value:
            return _redact_sensitive(" ".join(str(part) for part in value))
        if isinstance(value, dict):
            nested = _first_string(value, keys)
            if nested:
                return nested
    for container_key in ("item", "arguments", "args", "input", "params", "payload"):
        value = data.get(container_key)
        if isinstance(value, dict):
            nested = _first_string(value, keys)
            if nested:
                return nested
        if isinstance(value, str):
            nested = _json_string_value(value, keys)
            if nested:
                return _redact_sensitive(nested)
    return None


def _command_text(data: dict[str, Any]) -> str | None:
    for container in _command_containers(data):
        combined = _command_from_container(container)
        if combined:
            return _redact_sensitive(combined)
    return None


def _command_containers(data: dict[str, Any]) -> list[dict[str, Any]]:
    containers: list[dict[str, Any]] = [data]
    for key in ("command", "arguments", "args", "input", "params", "payload", "item"):
        value = data.get(key)
        if isinstance(value, dict):
            containers.append(value)
        elif isinstance(value, str):
            parsed = _json_object(value)
            if parsed is not None:
                containers.append(parsed)
    return containers


def _command_from_container(data: dict[str, Any]) -> str | None:
    command_value = data.get("command")
    if isinstance(command_value, str) and command_value.strip():
        return command_value
    if isinstance(command_value, list):
        return _join_command_parts(command_value)
    if isinstance(command_value, dict):
        nested = _command_from_container(command_value)
        if nested:
            return nested

    cmd = data.get("cmd")
    args = data.get("args")
    argv = data.get("argv")
    if isinstance(cmd, str) and cmd.strip():
        if isinstance(args, list) and args:
            return _join_command_parts([cmd, *args])
        if isinstance(argv, list) and argv:
            return _join_command_parts([cmd, *argv])
        return cmd
    if isinstance(args, list) and args:
        return _join_command_parts(args)
    if isinstance(argv, list) and argv:
        return _join_command_parts(argv)
    return None


def _join_command_parts(parts: list[Any]) -> str:
    return " ".join(shlex.quote(str(part)) for part in parts if str(part))


def _json_object(value: str) -> dict[str, Any] | None:
    text = value.strip()
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _json_string_value(value: str, keys: tuple[str, ...]) -> str | None:
    text = value.strip()
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, dict):
        return _first_string(parsed, keys)
    return None


def _file_action(method: str, params: dict[str, Any]) -> tuple[str, str, bool] | None:
    token = " ".join(part for part in [method, _tool_name(params) or "", _item_type(params) or ""]).lower()
    if any(value in token for value in ("exec_command", "command")):
        return None
    is_active = any(value in method for value in ("begin", "delta", "updated", "start"))
    if any(value in token for value in ("apply_patch", "write_file", "edit_file", "replace_file", "patch_file", "file/write", "file/edit", "filesystem.write", "filesystem.edit")):
        return ("編集しています", "編集しました", is_active)
    if any(value in token for value in ("read_file", "open_file", "file/read", "filesystem.read", "filesystem.open")):
        return ("読み取っています", "読み取りました", is_active)
    return None


def _file_path(params: dict[str, Any]) -> str | None:
    path = _first_string(params, ("path", "file", "filePath", "filepath", "target", "target_file"))
    if path:
        return path
    item = params.get("item")
    if isinstance(item, dict):
        return _first_string(item, ("path", "file", "filePath", "filepath", "target", "target_file"))
    return None


def _item_type(params: dict[str, Any]) -> str | None:
    item = params.get("item")
    if isinstance(item, dict):
        value = item.get("type")
        if isinstance(value, str) and value:
            return value
    return None


def _tool_name(params: dict[str, Any]) -> str | None:
    name = _first_string(params, ("name", "toolName", "tool_name"))
    if name:
        return _short_text(name)
    item = params.get("item")
    if isinstance(item, dict):
        return _first_string(item, ("name", "toolName", "tool_name", "title"))
    return None


def _redact_sensitive(value: str) -> str:
    authorization_redacted = re.sub(
        r"(?i)\bauthorization\b\s*[:=]\s*(bearer\s+)?[A-Za-z0-9._~+/=-]{6,}",
        "Authorization=<redacted>",
        value,
    )
    bearer_redacted = re.sub(r"(?i)(bearer|token)\s+[A-Za-z0-9._~+/=-]{16,}", r"\1 <redacted>", authorization_redacted)
    return re.sub(
        r'(?i)\b(authorization|api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|cookie|password|secret)\b\s*[:=]\s*([^\s,;\'"]+)',
        r"\1=<redacted>",
        bearer_redacted,
    )


def _short_text(value: str, limit: int = 96) -> str:
    collapsed = " ".join(value.split())
    if len(collapsed) <= limit:
        return collapsed
    return f"{collapsed[:limit - 1]}..."


def _is_thread_not_found(exc: AppError) -> bool:
    message = exc.message.lower()
    return "thread not found" in message or ("not found" in message and "thread" in message)


def _is_no_active_turn(exc: AppError) -> bool:
    return "no active turn" in exc.message.lower()


def _opencode_inbox_id(request_id: str) -> str:
    return "msg_" + hashlib.sha256(request_id.encode()).hexdigest()


def _receipt_attachments(attachments: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    # A Web retry stages the same bytes under a new task directory.
    return [{key: value for key, value in item.items() if key != "path"} if item.get("sha256") else item for item in attachments or []]


def _steer_payload_hash(run_id: str, content: str, attachments: list[dict[str, Any]] | None) -> str:
    return hashlib.sha256(json.dumps(["steer", run_id, content, _receipt_attachments(attachments)], sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _candidate_thread_ids(chat_id: str, codex_session_id: Any) -> list[str]:
    candidates = [chat_id]
    if codex_session_id:
        value = str(codex_session_id)
        if value not in candidates:
            candidates.append(value)
    return candidates


def _build_turn_input(content: str, attachments: list[dict[str, Any]], *, include_file_paths: bool = True, windows_distro: str | None = None) -> list[dict[str, Any]]:
    input_items: list[dict[str, Any]] = [{"type": "text", "text": content}]
    file_paths: list[str] = []
    for attachment in attachments:
        path = _validated_attachment_path(attachment)
        name = str(attachment.get("name") or path.name)
        kind = str(attachment.get("kind") or "file")
        input_path = str(path) if windows_distro is None else require_windows_working_directory(str(path), windows_distro)
        if kind == "image" or _looks_like_image(path):
            input_items.append({"type": "localImage", "path": input_path})
        else:
            input_items.append({"type": "mention", "name": name, "path": input_path})
            file_paths.append(input_path)
    if file_paths and include_file_paths:
        input_items[0]["text"] = _content_with_direct_attachment_instruction(content, file_paths)
    return input_items


def _content_with_direct_attachment_instruction(content: str, file_paths: list[str]) -> str:
    lines = [
        content.rstrip(),
        "",
        "添付ファイルは次の絶対パスにあります。記載されたファイルを直接確認し、同名ファイルをプロジェクト内や他の場所から探さないでください。",
    ]
    lines.extend(f"- {path}" for path in file_paths)
    return "\n".join(lines)


def _provider_context_prompt(prior_context: str, current_request: str) -> str:
    return (
        PROVIDER_CONTEXT_PREFIX
        + "提供元固有の推論状態は引き継がれていないため、必要な事実だけを会話の文脈として利用してください。\n\n"
        "--- 過去の会話 ---\n"
        f"{prior_context}\n"
        "--- 過去の会話ここまで ---\n\n"
        "--- 今回の依頼 ---\n"
        f"{current_request}"
    )


def _bounded_provider_context(entries: list[str]) -> str:
    selected: list[str] = []
    used = 0
    separator_chars = 2
    for entry in reversed(entries):
        extra = len(entry) + (separator_chars if selected else 0)
        if used + extra <= PROVIDER_CONTEXT_MAX_CHARS:
            selected.append(entry)
            used += extra
            continue
        if not selected:
            marker = "[前半を省略]\n"
            selected.append(marker + entry[-(PROVIDER_CONTEXT_MAX_CHARS - len(marker)):])
        break
    selected.reverse()
    return "\n\n".join(selected)


def _validated_attachment_path(attachment: dict[str, Any]) -> Path:
    value = attachment.get("path")
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise AppError("attachment_invalid", "Attachment path is invalid.", 400)
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise AppError("attachment_invalid", "Attachment path must be absolute.", 400)
    try:
        resolved = path.resolve()
    except OSError as exc:
        raise AppError("attachment_not_found", "Attachment path could not be resolved.", 404) from exc
    if not resolved.is_file():
        raise AppError("attachment_not_found", "Attachment file was not found.", 404)
    return resolved


def _looks_like_image(path: Path) -> bool:
    return path.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def _content_with_attachment_summary(content: str, attachments: list[dict[str, Any]]) -> str:
    if not attachments:
        return content
    lines = [content.rstrip(), "", "Attachments:"]
    for attachment in attachments:
        name = str(attachment.get("name") or Path(str(attachment.get("path") or "")).name or "attachment")
        path = str(attachment.get("path") or "")
        if _is_clipboard_attachment_name(name):
            lines.append(f"- {name}")
        else:
            lines.append(f"- {name}: {path}")
    return "\n".join(lines)


def _is_clipboard_attachment_name(name: str) -> bool:
    value = name.lower()
    return value.startswith("clipboard-") or value.startswith("codex-clipboard-")


async def _resolve_windows_model_settings(app_server: AppServerClient, settings: AppServerRuntimeSettings) -> AppServerRuntimeSettings:
    # Explicitly reapply resolved defaults so a previous turn's choices do not stick.
    response = await app_server.request("model/list", {})
    requested = codex_model(settings.model)
    rows = [row for row in response.get("data", []) if isinstance(row, dict)]
    row = next((row for row in rows if (row.get("id") == requested if requested else row.get("isDefault") is True)), None)
    if not row or not isinstance(row.get("id"), str):
        raise AppError("windows_model_unavailable", "選択したモデルをWindows版Codexの一覧で確認できませんでした。", 422)
    return replace(settings, model=model_provider_for_model(settings.model) + ":" + row["id"],
                   reasoning_effort=settings.reasoning_effort or str(row.get("defaultReasoningEffort") or ""))


async def _apply_codex_lite_thread_settings(app_server: AppServerClient, thread_id: str, settings: AppServerRuntimeSettings) -> None:
    params: dict[str, Any] = {
        "threadId": thread_id,
        "approvalPolicy": settings.approval_policy,
        "approvalsReviewer": settings.approvals_reviewer,
        "permissions": settings.permission_profile,
    }
    if codex_model(settings.model).removeprefix(OPENCODE_PREFIX):
        params["model"] = codex_model(settings.model).removeprefix(OPENCODE_PREFIX)
    if settings.reasoning_effort:
        params["effort"] = settings.reasoning_effort
    await app_server.request("thread/settings/update", params)


def _chat_out(project_id: str, thread: dict[str, Any]) -> dict:
    return {
        "id": thread["id"],
        "projectId": project_id,
        "title": thread.get("name") or thread.get("preview") or "New Chat",
        "codexSessionId": thread.get("sessionId"),
        "createdAt": _iso_from_epoch(thread.get("createdAt")),
        "updatedAt": _iso_from_epoch(thread.get("updatedAt") or thread.get("recencyAt") or thread.get("createdAt")),
        "hasAutomation": False,
        "hasEnabledAutomation": False,
    }


def _persisted_run_activity_messages(db: Database, chat_id: str, after: datetime | None = None, *, states: dict | None = None, event_after: int = 0, event_until: int = 9223372036854775807, wsl_distro: str = "") -> tuple[list[dict], list[tuple[datetime, datetime]]]:
    rows = db.fetchall(
        """
        SELECT re.run_id, re.sequence, re.data_json, re.created_at,
               p.path AS project_path,
               r.started_at, r.finished_at, r.status, r.provider
        FROM runs r
        CROSS JOIN run_events re ON re.run_id = r.id
        JOIN chats c ON c.id = r.chat_id
        JOIN projects p ON p.id = c.project_id
        WHERE r.chat_id = ? AND re.event = 'progress'
          AND re.rowid > ? AND re.rowid <= ?
          AND (? IS NULL OR julianday(re.created_at) >= julianday(?))
        ORDER BY re.created_at, re.run_id, re.sequence
        """,
        (chat_id, event_after, event_until, after.isoformat() if after else None, after.isoformat() if after else None),
    )
    activities: dict[tuple[str, str], dict[str, Any]] = states if states is not None else {}
    windows_by_run: dict[str, tuple[datetime, datetime]] = {}
    now = datetime.now(timezone.utc)

    for row in rows:
        run_id = str(row["run_id"])
        created_at = str(row["created_at"] or "")
        created = _parse_message_timestamp(created_at)
        if after is not None and created <= after:
            continue
        started = _parse_message_timestamp(str(row.get("started_at") or created_at))
        finished_value = row.get("finished_at")
        finished = _parse_message_timestamp(str(finished_value or created_at))
        if str(row.get("status") or "") == "running":
            finished = now
        previous_window = windows_by_run.get(run_id)
        if previous_window is None:
            windows_by_run[run_id] = (started, max(finished, created))
        else:
            windows_by_run[run_id] = (min(previous_window[0], started), max(previous_window[1], finished, created))

        try:
            data = json.loads(str(row["data_json"]))
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        method = str(data.get("method") or "")
        summary = str(data.get("summary") or method).strip()
        details_text = str(data.get("details") or "")
        try:
            details = json.loads(details_text) if details_text else {}
        except json.JSONDecodeError:
            details = {}
        if not isinstance(details, dict):
            details = {}

        if _is_reasoning_delta_method(method):
            item_id = str(details.get("itemId") or f"reasoning-{row['sequence']}")
            delta = details.get("delta")
            if not isinstance(delta, str) or not delta:
                continue
            key = (run_id, f"reasoning:{item_id}")
            state = activities.setdefault(
                key,
                _activity_state(run_id, row, "推論", method),
            )
            state["detail_parts"].append(delta)
            continue

        item = details.get("item")
        if isinstance(item, dict):
            item_type = str(item.get("type") or "")
            if item_type in {"agentMessage", "userMessage", "reasoning", "contextCompaction"}:
                continue
            item_id = str(item.get("id") or f"item-{row['sequence']}")
            key = (run_id, f"item:{item_id}")
            notification = AppServerNotification(method, details)
            state = activities.setdefault(
                key,
                _activity_state(run_id, row, _notification_summary(notification), method),
            )
            state["summary"] = _notification_summary(notification)
            state["method"] = method
            rendered_details = _notification_details(notification)
            if item_type == "imageView":
                rendered_details = _inline_activity_image(
                    item, str(row.get("project_path") or ""),
                    wsl_distro if row.get("provider") in WINDOWS_PROVIDERS else None,
                )
            if rendered_details:
                state["base_details"] = rendered_details
            continue

        if method == "item/commandExecution/outputDelta":
            item_id = str(details.get("itemId") or "command")
            delta = details.get("delta")
            if isinstance(delta, str) and delta:
                key = (run_id, f"item:{item_id}")
                state = activities.setdefault(
                    key,
                    _activity_state(run_id, row, "コマンド出力", method),
                )
                state["detail_parts"].append(delta)
            continue

        if not _is_history_activity_method(method, summary):
            continue
        key = (run_id, f"event:{row['sequence']}")
        state = _activity_state(run_id, row, summary, method)
        state["base_details"] = details_text
        activities[key] = state

    messages: list[dict] = []
    for state in activities.values():
        base_details = str(state.get("base_details") or "").rstrip()
        streamed_details = "".join(state["detail_parts"]).rstrip()
        if base_details and streamed_details and streamed_details not in base_details:
            activity_details = f"{base_details}\n\n{streamed_details}"
        else:
            activity_details = base_details or streamed_details
        messages.append(
            {
                "id": f"run-activity-{state['run_id']}-{state['first_sequence']}",
                "chatId": chat_id,
                "role": "status",
                "content": state["summary"],
                "runId": state["run_id"],
                "createdAt": state["created_at"],
                "kind": "status",
                "activityDetails": activity_details,
                "activityKind": "reasoning" if _is_reasoning_delta_method(str(state.get("method") or "")) else "work",
            }
        )
    messages.sort(key=_message_sort_key)
    return messages, list(windows_by_run.values())


def _inline_activity_image(item: dict[str, Any], project_path: str, windows_distro: str | None = None) -> str:
    """Return a bounded data URL so both local and remote UIs can render it."""
    raw_path = str(item.get("path") or "").strip()
    if not raw_path or not project_path:
        return ""
    if windows_distro is not None:
        raw_path = windows_path_to_wsl(raw_path, windows_distro) or ""
        if not raw_path:
            return ""
    try:
        root = Path(project_path).resolve()
        image_path = Path(raw_path).resolve()
        if not image_path.is_relative_to(root) or not image_path.is_file():
            return ""
        if image_path.stat().st_size > INLINE_ACTIVITY_IMAGE_MAX_BYTES:
            return ""
        mime_type, _ = mimetypes.guess_type(image_path.name)
        if mime_type not in {"image/png", "image/jpeg", "image/gif", "image/webp"}:
            return ""
        encoded = base64.b64encode(image_path.read_bytes()).decode("ascii")
    except (OSError, ValueError):
        return ""
    data_url = f"data:{mime_type};base64,{encoded}"
    return f"![画像]({data_url})"


def _activity_state(run_id: str, row: dict, summary: str, method: str) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "first_sequence": int(row["sequence"]),
        "created_at": str(row["created_at"] or ""),
        "summary": summary,
        "method": method,
        "base_details": "",
        "detail_parts": [],
    }


def _is_reasoning_delta_method(method: str) -> bool:
    return method.startswith("item/reasoning/",) and "delta" in method.lower()


def _is_history_activity_method(method: str, summary: str) -> bool:
    if not method or method.startswith("item/agentMessage"):
        return False
    if method in {"turn/steer", "app_server/reconnecting", "app_server/run_adopted"}:
        return False
    if summary in {"inProgress", "completed", "agentMessage", "userMessage", "assistantMessage", "systemMessage", "toolMessage"}:
        return False
    return method.startswith(("item/", "exec_command_", "mcp_tool_call_", "apply_patch_"))


def _message_in_run_windows(message: dict, windows: list[tuple[datetime, datetime]]) -> bool:
    timestamp = _message_timestamp(message)
    return any(start <= timestamp <= finish for start, finish in windows)


def _parse_message_timestamp(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return datetime.fromtimestamp(0, tz=timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _merge_messages(transcript_messages: list[dict], local_messages: list[dict]) -> list[dict]:
    seen_ids: set[str] = set()
    merged_with_source: list[tuple[dict, str]] = []
    for message, source in [*((message, "transcript") for message in transcript_messages), *((message, "local") for message in local_messages)]:
        message_id = str(message.get("id") or "")
        if message_id and message_id in seen_ids:
            continue
        if message_id:
            seen_ids.add(message_id)
        merged_with_source.append((message, source))

    sorted_messages = sorted(merged_with_source, key=lambda item: _message_sort_key(item[0]))
    deduped: list[tuple[dict, str]] = []
    for message, source in sorted_messages:
        if deduped and _is_same_adjacent_message(deduped[-1][0], message):
            _, previous_source = deduped[-1]
            if previous_source == "local" and source == "transcript":
                deduped[-1] = (message, source)
            continue
        deduped.append((message, source))
    return [message for message, _ in deduped]


def _recover_truncated_local_conclusions(transcript_messages: list[dict], local_messages: list[dict]) -> list[dict]:
    transcript_conclusions = [
        message
        for message in transcript_messages
        if str(message.get("role") or "").lower() == "assistant"
        and str(message.get("kind") or "") == "conclusion"
        and str(message.get("content") or "")
    ]
    if not transcript_conclusions:
        return local_messages

    recovered: list[dict] = []
    for local in local_messages:
        local_content = str(local.get("content") or "")
        if (
            str(local.get("role") or "").lower() != "assistant"
            or str(local.get("kind") or "") != "conclusion"
            or not local.get("runId")
            or not local_content
        ):
            recovered.append(local)
            continue

        local_timestamp = _message_timestamp(local)
        candidates = [
            transcript
            for transcript in transcript_conclusions
            if len(str(transcript.get("content") or "")) > len(local_content)
            and str(transcript.get("content") or "").startswith(local_content)
            and abs((_message_timestamp(transcript) - local_timestamp).total_seconds()) <= 10
        ]
        if not candidates:
            recovered.append(local)
            continue

        best = min(
            candidates,
            key=lambda transcript: (
                abs((_message_timestamp(transcript) - local_timestamp).total_seconds()),
                -len(str(transcript.get("content") or "")),
            ),
        )
        recovered.append({**local, "content": str(best.get("content") or "")})
    return recovered


def _is_same_adjacent_message(previous: dict, current: dict) -> bool:
    previous_role = str(previous.get("role") or "").strip().lower()
    current_role = str(current.get("role") or "").strip().lower()
    if not previous_role or previous_role != current_role:
        return False
    if _message_content_key(str(previous.get("content") or "")) != _message_content_key(str(current.get("content") or "")):
        return False
    return _message_time_slot(previous) == _message_time_slot(current)


def _message_content_key(content: str) -> str:
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    return normalized.strip()


def _message_time_slot(message: dict) -> datetime:
    return _message_timestamp(message).replace(microsecond=0)


def _message_sort_key(message: dict) -> datetime:
    # Python's sort is stable, so messages with the same second retain their
    # transcript/local insertion order instead of being shuffled by random IDs.
    return _message_timestamp(message)


def _message_timestamp(message: dict) -> datetime:
    value = str(message.get("createdAt") or "")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


def _run_out(run_id: str, run: AppServerActiveRun) -> dict:
    return {
        "id": run_id,
        "chatId": run.chat_id,
        "threadId": run.thread_id,
        "turnId": run.turn_id,
        "provider": run.provider,
        "status": run.status,
        "pid": None,
        "exitCode": 0 if run.status == "succeeded" else None,
        "startedAt": run.started_at,
        "finishedAt": run.finished_at,
        "logPath": None,
        "error": run.error,
        "reconnectCount": run.reconnect_count,
        "lastReconnectAt": run.last_reconnect_at,
        "lastReconnectMessage": run.last_reconnect_message,
        "watcherAlive": run.watcher_alive,
        "lastNotificationAt": run.last_notification_at,
        "lastNotificationMethod": run.last_notification_method,
        "lastReconcileAt": run.last_reconcile_at,
        "lastThreadStatus": run.last_thread_status,
        "lastReconcileError": run.last_reconcile_error,
        "terminalReason": run.terminal_reason,
        "revision": run.revision,
        "adopted": run.adopted,
        "pendingApprovals": [
            {
                "requestId": request_id,
                "method": approval.get("method"),
                "reason": approval.get("reason"),
                "command": approval.get("command"),
                "cwd": approval.get("cwd"),
                "availableDecisions": approval.get("availableDecisions"),
                "savePatterns": approval.get("savePatterns"),
            }
            for request_id, approval in run.pending_approvals.items()
        ],
    }


def _stored_run_out(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "chatId": row["chat_id"],
        "threadId": row.get("thread_id"),
        "turnId": row.get("turn_id"),
        "provider": row.get("provider"),
        "status": row["status"],
        "pid": row.get("pid"),
        "exitCode": row.get("exit_code"),
        "startedAt": row.get("started_at"),
        "finishedAt": row.get("finished_at"),
        "logPath": row.get("log_path"),
        "error": row.get("error"),
        "watcherAlive": row.get("watcher_state") == "watching",
        "lastNotificationAt": row.get("last_event_at"),
        "lastNotificationMethod": row.get("last_event_method"),
        "lastReconcileAt": row.get("last_reconcile_at"),
        "lastThreadStatus": row.get("last_thread_status"),
        "lastReconcileError": row.get("last_reconcile_error"),
        "terminalReason": row.get("terminal_reason"),
        "revision": row.get("revision") or 0,
        "adopted": bool(row.get("adopted")),
        "pendingApprovals": [],
    }


def _iso_from_epoch(value: Any) -> str:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, str) and value:
        return value
    return utc_now()


def _usage_window(value: Any) -> dict | None:
    if not isinstance(value, dict):
        return None
    used_percent = _number(value.get("usedPercent"))
    window_minutes = _number(value.get("windowDurationMins"))
    resets_at = _iso_from_epoch(value.get("resetsAt")) if value.get("resetsAt") is not None else None
    if used_percent is None or window_minutes is None:
        return None
    used = max(0.0, min(100.0, used_percent))
    return {
        "usedPercent": used,
        "remainingPercent": max(0.0, 100.0 - used),
        "windowMinutes": int(window_minutes),
        "resetsAt": resets_at,
    }


def _window_for_minutes(windows: list[dict | None], minutes: int) -> dict | None:
    for window in windows:
        if window is not None and abs(int(window["windowMinutes"]) - minutes) <= 1:
            return window
    return None


def _reset_credits(value: Any) -> dict | None:
    if not isinstance(value, dict):
        return None
    available_count = value.get("availableCount")
    return {"availableCount": int(available_count)} if isinstance(available_count, int) else None


def _codex_credits(value: Any) -> dict | None:
    if not isinstance(value, dict):
        return None
    balance = value.get("balance")
    if isinstance(balance, bool) or not isinstance(balance, (str, int, float)):
        balance = None
    else:
        balance = str(balance)
    has_credits = value.get("hasCredits") if isinstance(value.get("hasCredits"), bool) else False
    unlimited = value.get("unlimited") if isinstance(value.get("unlimited"), bool) else False
    if balance is None and not has_credits and not unlimited:
        return None
    return {"hasCredits": has_credits, "unlimited": unlimited, "balance": balance}


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None
