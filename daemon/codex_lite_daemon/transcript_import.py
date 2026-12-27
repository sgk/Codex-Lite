from __future__ import annotations

import json
import os
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .codex_state import CodexStateService, CodexThreadMetadata
from .config import Config
from .deepseek import DEEPSEEK_PROVIDER
from .openai_api import OPENAI_API_PROVIDER, api_home
from .errors import AppError
from .provider_context import visible_user_request
from .services import ChatService, ProjectService
from .windows_runtime import WINDOWS_CODEX_PROVIDER, WINDOWS_OPENAI_API_MODEL_PREFIX, WINDOWS_OPENAI_API_PROVIDER, WINDOWS_PROVIDERS, windows_history_home, windows_path_to_wsl


JSONL_HISTORY_PROVIDERS = frozenset({"openai", OPENAI_API_PROVIDER, DEEPSEEK_PROVIDER})


@dataclass
class ProjectCandidate:
    path: Path
    thread_count: int = 0
    last_used_at: str | None = None


@dataclass
class TranscriptSession:
    id: str
    path: Path
    title: str
    transcript_path: Path | None
    timestamp: str | None = None
    created_at: str | None = None
    archived_at: str | None = None
    archived: bool = False
    archived_state_known: bool = False
    can_continue: bool = False
    continue_disabled_reason: str | None = "このチャットは取り込み済み履歴のため、Codex Liteからは継続できません。"
    hidden: bool = False
    parent_thread_id: str | None = None
    provider: str = "openai"


class TranscriptImportService:
    def __init__(self, config: Config, projects: ProjectService, chats: ChatService, codex_state: CodexStateService | None = None) -> None:
        self.config = config
        self.projects = projects
        self.chats = chats
        self.codex_state = codex_state
        self._tail_cursor_lock = threading.Lock()
        self._tail_cursors: OrderedDict = OrderedDict()

    def list_project_candidates(self, native_sessions: list[TranscriptSession] | None = None) -> list[dict]:
        candidates: dict[Path, ProjectCandidate] = {}
        registered = {_path_key(Path(project["path"]).resolve()) for project in self.projects.list_projects()}
        known_ids = self._registered_session_ids()
        for session in [*self._transcript_sessions(), *(native_sessions or [])]:
            if session.hidden or session.archived or not session.can_continue or session.id in known_ids or _path_key(session.path) in registered:
                continue
            candidate = candidates.setdefault(session.path, ProjectCandidate(path=session.path))
            candidate.thread_count += 1
            if session.timestamp is not None and (candidate.last_used_at is None or session.timestamp > candidate.last_used_at):
                candidate.last_used_at = session.timestamp
        return [
            {
                "path": str(candidate.path),
                "name": candidate.path.name,
                "threadCount": candidate.thread_count,
                "lastUsedAt": candidate.last_used_at,
            }
            for candidate in sorted(candidates.values(), key=lambda item: item.last_used_at or "", reverse=True)
        ]

    def _registered_session_ids(self) -> set[str]:
        return {str(row["thread_id"]) for row in self.chats.db.fetchall("""
            SELECT id AS thread_id FROM chats UNION SELECT codex_session_id FROM chats
            UNION SELECT thread_id FROM chat_provider_threads UNION SELECT thread_id FROM handoff_hidden_threads
        """) if row["thread_id"]}

    def import_project_candidates(self, paths: list[str], native_sessions: list[TranscriptSession] | None = None) -> list[dict]:
        if not paths:
            return []
        imported: list[dict] = []
        sessions_by_path = self._sessions_by_path()
        for session in native_sessions or []:
            sessions_by_path.setdefault(session.path, []).append(session)
        with self.chats.db.transaction():
            candidates = self._candidates_from_paths(paths)
            known_ids = self._registered_session_ids()
            selected_sessions = {
                path: [session for session in sessions if not session.hidden and not session.archived
                       and session.can_continue and session.id not in known_ids]
                for path, sessions in sessions_by_path.items()
            }
            for candidate in candidates:
                path = Path(candidate["path"])
                if not any(sessions for session_path, sessions in selected_sessions.items() if _path_key(session_path) == _path_key(path)):
                    raise AppError("import_candidate_unavailable", "選択したプロジェクトに読み込み可能な履歴がありません。一覧を取得し直してください。", 409)
                project = self.projects.create_project(candidate["path"], candidate["name"])
                self.index_project(project, selected_sessions)
                imported.append(project)
        return imported

    def index_registered_projects(self) -> int:
        sessions_by_path = self._sessions_by_path()
        indexed = 0
        for project in self.projects.list_projects():
            indexed += self.index_project(project, sessions_by_path)
        return indexed

    def index_project(self, project: dict, sessions_by_path: dict[Path, list[TranscriptSession]] | None = None) -> int:
        try:
            project_path = Path(project["path"]).resolve()
        except OSError:
            project_path = Path(project["path"])
        indexed = 0
        all_sessions = sessions_by_path if sessions_by_path is not None else self._sessions_by_path()
        sessions = all_sessions.get(project_path, [])
        if not sessions:
            project_key = _path_key(project_path)
            sessions = [session for path, path_sessions in all_sessions.items() if _path_key(path) == project_key for session in path_sessions]
        # Absence from a filtered/temporarily incomplete snapshot is not an
        # archive instruction. Only explicit metadata may hide existing rows.
        confirmed_hidden_ids = {session.id for session in sessions
                                if session.hidden or (session.archived_state_known and session.archived)}
        for session in sessions:
            if session.hidden or session.archived or not session.can_continue:
                continue
            with self.chats.db._lock:
                if self.chats.db.fetchone("SELECT 1 FROM handoff_hidden_threads WHERE thread_id=?", (session.id,)):
                    continue
                indexed_chat = self.chats.upsert_chat_index(
                    project["id"],
                    session.id,
                    session.title,
                    session.id,
                    session.created_at or session.timestamp,
                    session.timestamp,
                    str(session.transcript_path) if session.transcript_path is not None else None,
                    session.archived_at if session.archived else None,
                    session.archived_state_known,
                    session.can_continue,
                    session.continue_disabled_reason,
                )
                self.chats.db.execute(
                    "UPDATE chats SET parent_thread_id = ? WHERE project_id = ? AND codex_session_id = ? AND parent_thread_id IS NOT ?",
                    (session.parent_thread_id, project["id"], session.id, session.parent_thread_id),
                )
                if session.provider in WINDOWS_PROVIDERS:
                    self.chats.upsert_provider_thread(
                        project["id"], indexed_chat["id"], session.provider, session.id,
                        str(session.transcript_path) if session.transcript_path is not None else None, history_initialized=True,
                    )
                    choice = WINDOWS_OPENAI_API_MODEL_PREFIX if session.provider == WINDOWS_OPENAI_API_PROVIDER else ""
                    self.chats.set_windows_execution(indexed_chat["id"], True, choice, "", only_if_missing=True)
            indexed += 1
        self.chats.archive_confirmed_imported_chats(project["id"], confirmed_hidden_ids)
        return indexed

    def _candidates_from_paths(self, paths: list[str]) -> list[dict]:
        candidates: list[dict] = []
        seen: set[Path] = set()
        registered = {_path_key(Path(project["path"]).resolve()) for project in self.projects.list_projects()}
        for value in paths:
            path = self._candidate_path(value)
            if path is None:
                raise AppError("import_candidate_unavailable", "選択したプロジェクトのディレクトリを読み込めません。一覧を取得し直してください。", 409)
            if _path_key(path) in registered or path in seen:
                continue
            seen.add(path)
            candidates.append({"path": str(path), "name": path.name, "threadCount": 0, "lastUsedAt": None})
        return candidates

    def _transcript_files(self, include_internal: bool = False) -> list[Path]:
        roots = []
        homes = self._all_codex_homes() if include_internal else self._codex_homes()
        for codex_home in homes:
            roots.append(codex_home / "sessions")
        files: list[Path] = []
        for root in roots:
            if root.exists():
                files.extend(root.glob("**/*.jsonl"))
        return files

    def _transcript_sessions(self, include_internal: bool = False) -> list[TranscriptSession]:
        # The Codex state DB is intentionally primary-home-only.  Internal
        # provider histories are looked up by JSONL path and never indexed as
        # separate user-visible chats.
        if include_internal:
            sessions_by_id: dict[str, TranscriptSession] = {}
            for transcript in self._transcript_files(include_internal=True):
                session = self._read_transcript_session(transcript)
                if session is not None:
                    sessions_by_id[session.id] = session
            return list(sessions_by_id.values())
        if self.codex_state is not None:
            codex_sessions: dict[str, TranscriptSession] = {}
            # Alternate provider threads are implementation details of a
            # known Lite chat. Identify them by ownership, never prompt text.
            internal_ids = {row["thread_id"] for row in self.chats.db.fetchall("""
                SELECT t.thread_id FROM chat_provider_threads t JOIN chats c ON c.id=t.chat_id
                WHERE t.provider='openai' AND t.thread_id<>c.id
                  AND t.thread_id<>COALESCE(c.codex_session_id, '')""")}
            for thread in self.codex_state.list_threads():
                session = self._session_from_codex_thread(thread, None)
                if session is not None:
                    session.hidden = session.hidden or session.id in internal_ids
                    codex_sessions[session.id] = session
            return list(codex_sessions.values())

        sessions_by_id: dict[str, TranscriptSession] = {}
        for transcript in self._transcript_files():
            session = self._read_transcript_session(transcript)
            if session is not None:
                sessions_by_id[session.id] = session
        return list(sessions_by_id.values())

    def _sessions_by_path(self) -> dict[Path, list[TranscriptSession]]:
        grouped: dict[Path, list[TranscriptSession]] = {}
        for session in self._transcript_sessions():
            grouped.setdefault(session.path, []).append(session)
        return grouped

    def _session_from_codex_thread(self, thread: CodexThreadMetadata, jsonl_session: TranscriptSession | None) -> TranscriptSession | None:
        transcript_path = thread.transcript_path or (jsonl_session.transcript_path if jsonl_session else None)
        return TranscriptSession(
            id=thread.id,
            path=thread.path,
            title=thread.title or (jsonl_session.title if jsonl_session else "New Chat"),
            transcript_path=transcript_path,
            timestamp=thread.updated_at or (jsonl_session.timestamp if jsonl_session else None),
            created_at=thread.created_at or (jsonl_session.created_at if jsonl_session else None),
            archived_at=thread.archived_at,
            archived=thread.archived,
            archived_state_known=True,
            can_continue=thread.can_continue,
            continue_disabled_reason=thread.continue_disabled_reason,
            hidden=thread.hidden,
            parent_thread_id=thread.parent_thread_id,
        )

    def _codex_homes(self) -> list[Path]:
        try:
            return [self.config.codex_home.resolve()]
        except OSError:
            return [self.config.codex_home]

    def _all_codex_homes(self) -> list[Path]:
        homes = self._codex_homes()
        for provider_home in (self.config.deepseek_codex_home, api_home(self.config.app_data_dir)):
            if provider_home is None:
                continue
            try:
                resolved = provider_home.resolve()
            except OSError:
                resolved = provider_home
            if resolved not in homes:
                homes.append(resolved)
        return homes

    def _read_session_meta(self, path: Path) -> dict[str, Any]:
        session = self._read_transcript_session(path)
        if session is None:
            return {}
        return {"id": session.id, "cwd": str(session.path), "timestamp": session.timestamp}

    def _read_transcript_session(self, path: Path, allow_missing_cwd: bool = False, metadata_only: bool = False) -> TranscriptSession | None:
        meta: dict[str, Any] | None = None
        last_timestamp: str | None = None
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for _, line in zip(range(200), handle):
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    item_timestamp = item.get("timestamp")
                    if isinstance(item_timestamp, str):
                        last_timestamp = item_timestamp
                    if meta is None and item.get("type") == "session_meta" and isinstance(item.get("payload"), dict):
                        meta = item["payload"]
                    if meta is None:
                        found = _find_cwd_payload(item)
                        if found is not None:
                            meta = found
                    if metadata_only and meta is not None:
                        break
            for line in (() if metadata_only else _tail_lines(path)):
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                item_timestamp = item.get("timestamp")
                if isinstance(item_timestamp, str):
                    last_timestamp = item_timestamp
        except OSError:
            return None
        if meta is None:
            return None
        cwd = meta.get("cwd")
        session_id = meta.get("id")
        if not isinstance(cwd, str) or not isinstance(session_id, str) or not session_id.strip():
            return None
        project_path = self._candidate_path(cwd)
        if project_path is None and allow_missing_cwd:
            project_path = self._historical_candidate_path(cwd)
        if project_path is None:
            return None
        timestamp = meta.get("timestamp")
        session_timestamp = last_timestamp or (timestamp if isinstance(timestamp, str) else None)
        return TranscriptSession(
            id=session_id,
            path=project_path,
            title="New Chat",
            transcript_path=path,
            timestamp=session_timestamp,
            can_continue=False,
            continue_disabled_reason="このチャットはJSONLから取り込んだ履歴のため、Codex Liteからは継続できません。",
        )

    def list_messages(self, project_path: str, session_id: str, chat_id: str, transcript_path: str | None = None, include_internal: bool = False) -> list[dict]:
        transcript = self._validated_transcript_path(transcript_path, project_path, session_id, include_internal=include_internal, require_project_match=False) if transcript_path else None
        if transcript is None:
            transcript = self._find_transcript_path(project_path, session_id, include_internal=include_internal)
        if transcript is None:
            return []
        messages: list[dict] = []
        pending_calls: dict[str, dict[str, Any]] = {}
        try:
            with transcript.open("rb") as handle:
                while True:
                    offset = handle.tell()
                    line = handle.readline()
                    if not line:
                        break
                    try:
                        item = json.loads(line.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(item, dict):
                        continue
                    message = _transcript_message(chat_id, item, f"byte-{offset}", pending_calls)
                    if message is not None:
                        messages.append(message)
        except OSError:
            return []
        return messages

    def read_message_tail(self, path: Path, chat_id: str, limit: int, before: tuple | None = None, include_activity: bool = True) -> tuple[list[dict], bool]:
        """Read only the necessary suffix. Hidden tool/reasoning rows do not consume a page."""
        result: list[dict] = []
        stat = path.stat()
        signature = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        cache_key = (str(path), chat_id)
        with self._tail_cursor_lock:
            cached = self._tail_cursors.get(cache_key)
            offsets = dict(cached[1]) if cached and cached[0] == signature else {}
        end_offset = offsets.get(before[1]) if before else None
        groups: dict[datetime, int] = {}
        recent_items: list[tuple[int, dict]] = []
        recent_complete = before is not None or not include_activity
        boundary: datetime | None = None
        for offset, line in _reverse_lines(path, end_offset=end_offset):
            try:
                item = json.loads(line.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            if not isinstance(item, dict):
                continue
            payload = item.get("payload")
            if not isinstance(payload, dict):
                continue
            is_assistant = item.get("type") == "response_item" and payload.get("type") == "message" and payload.get("role") == "assistant"
            if not recent_complete:
                if is_assistant:
                    recent_complete = True
                else:
                    recent_items.append((offset, item))
            visible = (item.get("type") == "event_msg" and payload.get("type") == "user_message") or (
                is_assistant
            )
            if not visible:
                continue
            message = _transcript_message(chat_id, item, f"byte-{offset}")
            if message is None:
                continue
            timestamp = _tail_timestamp(message)
            groups[timestamp] = max(groups.get(timestamp, 0), offset + len(line))
            if before is not None and (timestamp, message["id"]) >= before:
                continue
            result.append(message)
            if boundary is not None and timestamp < boundary:
                break
            if len(result) == limit:
                boundary = timestamp
        # Include timestamp ties before applying the same cursor/ID ordering as the API.
        result.reverse()
        result.sort(key=lambda message: (_tail_timestamp(message), message["id"]))
        for message in result:
            offsets[message["id"]] = groups[_tail_timestamp(message)]
        with self._tail_cursor_lock:
            self._tail_cursors[cache_key] = (signature, dict(list(offsets.items())[-2048:]))
            self._tail_cursors.move_to_end(cache_key)
            while len(self._tail_cursors) > 32:
                self._tail_cursors.popitem(last=False)
        has_more = len(result) > limit
        page = result[-limit:]
        pending: dict[str, dict[str, Any]] = {}
        for offset, item in reversed(recent_items):
            message = _transcript_message(chat_id, item, f"byte-{offset}", pending)
            if message is not None and message.get("role") == "status":
                page.append(message)
        return page, has_more

    def archived_sessions(self, project_path: str) -> list[TranscriptSession]:
        if self.codex_state is None:
            return []
        project = Path(project_path).resolve()
        return [
            session for session in self._transcript_sessions()
            if session.path == project and session.archived_state_known and session.archived and not session.hidden
        ]

    def _provider_home(self, provider: str) -> Path | None:
        if provider == OPENAI_API_PROVIDER:
            return api_home(self.config.app_data_dir)
        if provider == DEEPSEEK_PROVIDER:
            return self.config.deepseek_codex_home
        return self.config.codex_home

    def missing_active_transcripts(self, provider: str, sources: dict[str, tuple[str, str | None]]) -> set[str]:
        if provider not in JSONL_HISTORY_PROVIDERS:
            return set()
        home = self._provider_home(provider)
        if home is None:
            return set()
        pending: dict[str, str] = {}
        try:
            root = home.resolve() / "sessions"
            for chat_id, (thread_id, saved_path) in sources.items():
                if saved_path:
                    path = Path(saved_path).resolve()
                    if not path.is_relative_to(root):
                        continue
                    if path.is_file():
                        continue
                pending[chat_id] = thread_id
            if not pending:
                return set()

            # Check standard rollout names within this provider's active
            # sessions once for all candidates, without reading JSONL contents.
            def raise_scan_error(error: OSError) -> None:
                if not isinstance(error, FileNotFoundError):
                    raise error

            thread_ids = set(pending.values())
            found = set()
            for directory, _, names in os.walk(root, onerror=raise_scan_error):
                for name in names:
                    if name.startswith("rollout-") and name.endswith(".jsonl"):
                        # Rollout filenames end with a UUID, which itself contains '-'.
                        thread_id = name.removesuffix(".jsonl")[-36:]
                        if thread_id in thread_ids:
                            path = (Path(directory) / name).resolve()
                            if path.is_relative_to(root) and path.is_file():
                                found.add(thread_id)
            return {chat_id for chat_id, thread_id in pending.items() if thread_id not in found}
        except (OSError, ValueError, RuntimeError):
            # Inaccessible or invalid paths cannot establish missing files.
            return set()

    def locate_restorable_history(self, project_path: str, provider: str, thread_id: str, saved_path: str | None) -> tuple[Path, Path]:
        if provider in WINDOWS_PROVIDERS:
            if result := self.windows_history_path(thread_id, saved_path, include_archived=True, provider=provider):
                return result
            raise AppError("archive_restore_missing", "Windows側に戻せる履歴ファイルが見つかりません。", 409)
        internal = provider != "openai"
        home = self._provider_home(provider)
        if home is not None:
            scope = home.resolve()
            active_root = scope / "sessions"
            path = self.find_transcript_path(project_path, thread_id, saved_path, include_internal=internal, include_archived=True)
            if path is not None and (path.is_relative_to(active_root) or path.is_relative_to(scope / "archived_sessions")):
                return active_root, path
        raise AppError("archive_restore_missing", "戻せる履歴ファイルが見つかりません。", 409)

    def windows_history_path(self, thread_id: str, saved_path: str | None, *, include_archived: bool = False, search: bool = True, provider: str = WINDOWS_CODEX_PROVIDER) -> tuple[Path, Path] | None:
        home = windows_history_home(provider) if provider != WINDOWS_CODEX_PROVIDER else windows_history_home()
        if home is None or not re.fullmatch(r"[0-9a-fA-F-]{36}", thread_id):
            return None
        active = home / "sessions"
        roots = (active, home / "archived_sessions") if include_archived else (active,)
        suffix = f"-{thread_id}.jsonl"

        def validate(candidate: Path) -> Path | None:
            path = candidate.resolve()
            if path.name.startswith("rollout-") and path.name.endswith(suffix) and any(path.is_relative_to(root) for root in roots) and path.is_file():
                return path
            return None

        try:
            if saved_path:
                mapped = windows_path_to_wsl(saved_path, self.config.wsl_distro_name)
                hint = Path(mapped or saved_path)
                if hint.is_absolute() and (known := validate(hint)) is not None:
                    return active, known
            if not search:
                return None
            candidates = active.glob(f"*/*/*/rollout-*{suffix}")
            found = {path for candidate in candidates if (path := validate(candidate)) is not None}
            if include_archived:
                found.update(path for candidate in roots[1].glob(f"rollout-*{suffix}") if (path := validate(candidate)) is not None)
            if len(found) == 1:
                return active, found.pop()
        except (OSError, ValueError, RuntimeError):
            return None
        return None

    def confirms_history_deleted(self, provider: str, thread_id: str, saved_paths: tuple[str | None, ...]) -> bool:
        if provider in {OPENAI_API_PROVIDER, *WINDOWS_PROVIDERS}:
            return False  # Do not read the separate profile's private DB to infer deletion.
        home = self.config.codex_home
        state = self.codex_state
        if provider == DEEPSEEK_PROVIDER:
            home = self.config.deepseek_codex_home
            sqlite_home = self.config.deepseek_codex_sqlite_home
            if home is None or sqlite_home is None:
                return False
            state = CodexStateService(replace(self.config, codex_home=home, codex_sqlite_home=sqlite_home))
        if state is None or not state.confirms_thread_absent(thread_id):
            return False

        def raise_scan_error(error: OSError) -> None:
            raise error

        try:
            roots = [home.resolve() / name for name in ("sessions", "archived_sessions")]
            for value in saved_paths:
                if not value:
                    continue
                path = Path(value).resolve()
                if not any(path.is_relative_to(root) for root in roots):
                    return False
                try:
                    path.stat()
                except FileNotFoundError:
                    continue
                return False
            suffix = f"-{thread_id}.jsonl"
            for root in roots:
                try:
                    root.stat()
                except FileNotFoundError:
                    continue
                for _, _, names in os.walk(root, onerror=raise_scan_error):
                    if any(name.endswith(suffix) for name in names):
                        return False
        except OSError:
            return False
        return True

    def find_transcript_path(self, project_path: str, session_id: str, transcript_path: str | None = None, include_internal: bool = False, include_archived: bool = False) -> Path | None:
        if transcript_path:
            transcript = self._validated_transcript_path(
                transcript_path,
                project_path,
                session_id,
                include_internal=include_internal,
                require_project_match=False,
            )
            if transcript is not None:
                return transcript
        path = self._find_transcript_path(project_path, session_id, include_internal=include_internal)
        if path is not None and path.is_file():
            return path
        if include_archived:
            homes = self._all_codex_homes() if include_internal else self._codex_homes()
            for home in homes:
                for candidate in (home / "archived_sessions").glob("*.jsonl"):
                    if candidate.stem.endswith(f"-{session_id}"):
                        resolved = self._validated_transcript_path(str(candidate), project_path, session_id, include_internal=include_internal)
                        if resolved is not None:
                            return resolved
        return path

    def _find_transcript_path(self, project_path: str, session_id: str, include_internal: bool = False) -> Path | None:
        try:
            resolved_project = Path(project_path).resolve()
        except OSError:
            resolved_project = Path(project_path)
        for session in self._transcript_sessions(include_internal=include_internal):
            if session.id == session_id and session.path == resolved_project:
                return session.transcript_path
        return None

    def _validated_transcript_path(
        self,
        value: str | None,
        project_path: str,
        session_id: str,
        include_internal: bool = False,
        require_project_match: bool = True,
    ) -> Path | None:
        if not value or "\x00" in value:
            return None
        path = Path(value)
        try:
            resolved = path.resolve()
        except OSError:
            return None
        if not resolved.is_file() or resolved.suffix != ".jsonl":
            return None
        homes = self._all_codex_homes() if include_internal else self._codex_homes()
        allowed_roots = [home / child for home in homes for child in ("sessions", "archived_sessions")]
        if not any(resolved.is_relative_to(root) for root in allowed_roots):
            return None
        session = self._read_transcript_session(resolved, allow_missing_cwd=not require_project_match, metadata_only=True)
        if session is None or session.id != session_id:
            return None
        if require_project_match:
            try:
                resolved_project = Path(project_path).resolve()
            except OSError:
                resolved_project = Path(project_path)
            if session.path != resolved_project:
                return None
        return resolved

    def _candidate_path(self, value: str) -> Path | None:
        if "\x00" in value:
            return None
        path_value = _windows_path_to_wsl(value)
        if "\\" in path_value:
            return None
        path = Path(path_value)
        if not path.is_absolute():
            return None
        try:
            resolved = path.resolve()
        except OSError:
            return None
        if str(resolved).startswith("/mnt/c") and not self.config.allow_mnt_c_projects:
            return None
        if not resolved.exists() or not resolved.is_dir():
            return None
        return resolved

    def _historical_candidate_path(self, value: str) -> Path | None:
        if "\x00" in value:
            return None
        path_value = _windows_path_to_wsl(value)
        if "\\" in path_value:
            return None
        path = Path(path_value)
        if not path.is_absolute():
            return None
        try:
            resolved = path.resolve()
        except OSError:
            return None
        if str(resolved).startswith("/mnt/c") and not self.config.allow_mnt_c_projects:
            return None
        return resolved


def _find_cwd_payload(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        cwd = value.get("cwd")
        if isinstance(cwd, str):
            return value
        for child in value.values():
            found = _find_cwd_payload(child)
            if found is not None:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _find_cwd_payload(child)
            if found is not None:
                return found
    return None


def _tail_timestamp(message: dict) -> datetime:
    try:
        timestamp = datetime.fromisoformat(str(message.get("createdAt") or "").replace("Z", "+00:00"))
        return timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=timezone.utc)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


def _reverse_lines(path: Path, block_size: int = 64 * 1024, end_offset: int | None = None):
    """Yield (absolute byte offset, line) backwards, including unbounded/UTF-8 lines."""
    with path.open("rb") as handle:
        position = handle.seek(0, 2)
        if end_offset is not None:
            position = min(position, end_offset)
        suffix = b""
        while position:
            size = min(position, block_size)
            position -= size
            handle.seek(position)
            data = handle.read(size) + suffix
            parts = data.split(b"\n")
            offset = position + len(data)
            for line in reversed(parts[1:]):
                offset -= len(line)
                if line:
                    yield offset, line
                offset -= 1
            suffix = parts[0]
        if suffix:
            yield 0, suffix


def _transcript_message(chat_id: str, item: dict[str, Any], index: int | str, pending_calls: dict[str, dict[str, Any]] | None = None) -> dict | None:
    timestamp = item.get("timestamp")
    created_at = timestamp if isinstance(timestamp, str) else ""
    item_type = item.get("type")
    payload = item.get("payload")
    if item_type == "event_msg" and isinstance(payload, dict):
        user_item = payload.get("item") if payload.get("type") == "item_completed" else None
        if isinstance(user_item, dict) and user_item.get("type") == "UserMessage":
            content = _content_text(user_item.get("content"))
            message_id = user_item.get("id")
        elif payload.get("type") == "user_message":
            content = payload.get("message")
            message_id = payload.get("client_id")
        else:
            content = None
            message_id = None
        if isinstance(content, str) and content.strip():
            clean_content, attachments = _extract_user_message_attachments(visible_user_request(content))
            return {
                "id": str(message_id or f"{chat_id}-user-{index}"),
                "chatId": chat_id,
                "role": "user",
                "content": clean_content,
                "runId": None,
                "createdAt": created_at,
                "kind": "instruction",
                "attachments": attachments,
            }
        return None
    if item_type != "response_item" or not isinstance(payload, dict):
        return None
    payload_type = payload.get("type")
    if payload_type in {"function_call", "custom_tool_call"}:
        call_id = payload.get("call_id")
        if pending_calls is not None and isinstance(call_id, str) and call_id:
            pending_calls[call_id] = payload
        return None
    if payload_type in {"function_call_output", "custom_tool_call_output"}:
        return _transcript_function_call_message(chat_id, payload, index, created_at, pending_calls or {})
    if payload_type == "reasoning":
        reasoning = _reasoning_summary_text(payload)
        if not reasoning:
            return None
        return {
            "id": str(payload.get("id") or f"{chat_id}-reasoning-{index}"),
            "chatId": chat_id,
            "role": "status",
            "content": "推論の要約",
            "runId": None,
            "createdAt": created_at,
            "kind": "status",
            "activityDetails": reasoning,
        }
    if payload_type != "message" or payload.get("role") != "assistant":
        return None
    content = _content_text(payload.get("content"))
    if not content.strip():
        return None
    return {
        "id": str(payload.get("id") or f"{chat_id}-assistant-{index}"),
        "chatId": chat_id,
        "role": "assistant",
        "content": content,
        "runId": None,
        "createdAt": created_at,
        "kind": _assistant_message_kind(payload),
    }


def _assistant_message_kind(payload: dict[str, Any]) -> str:
    return "work" if payload.get("phase") == "commentary" else "conclusion"


def _transcript_function_call_message(
    chat_id: str,
    payload: dict[str, Any],
    index: int | str,
    created_at: str,
    pending_calls: dict[str, dict[str, Any]],
) -> dict | None:
    call_id = payload.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        return None
    call = pending_calls.pop(call_id, {})
    name = call.get("name")
    output = payload.get("output")
    arguments = call.get("arguments") if "arguments" in call else call.get("input")
    summary, details = _function_call_summary_and_details(
        str(name or "tool"),
        arguments if isinstance(call, dict) else None,
        output if isinstance(output, str) else "",
    )
    if not summary:
        return None
    return {
        "id": str(payload.get("id") or f"{chat_id}-tool-{index}-{call_id}"),
        "chatId": chat_id,
        "role": "status",
        "content": summary,
        "runId": None,
        "createdAt": created_at,
        "kind": "status",
        "activityDetails": details,
    }


def _function_call_summary_and_details(name: str, arguments: Any, output: str) -> tuple[str, str]:
    if name == "exec_command":
        command = ""
        workdir = ""
        if isinstance(arguments, str):
            try:
                parsed = json.loads(arguments)
            except json.JSONDecodeError:
                parsed = {}
            if isinstance(parsed, dict):
                command = _redact_sensitive(str(parsed.get("cmd") or ""))
                workdir = str(parsed.get("workdir") or "")
        summary = f"コマンドを実行しました: {_short_text(command)}" if command else "コマンドを実行しました"
        detail_lines = []
        if workdir:
            detail_lines.append(f"$ cd {workdir}")
        if command:
            detail_lines.append(f"$ {command}")
        if output:
            detail_lines.extend(["", _redact_sensitive(output.rstrip())])
        return summary, "\n".join(detail_lines).strip()
    summary = f"ツールを実行しました: {_short_text(name)}" if name else "ツールを実行しました"
    detail_lines = []
    formatted_arguments = _format_tool_value(arguments)
    if formatted_arguments:
        detail_lines.extend(["引数:", formatted_arguments])
    if output:
        if detail_lines:
            detail_lines.append("")
        detail_lines.extend(["結果:", _redact_sensitive(output.rstrip())])
    return summary, "\n".join(detail_lines).strip()


def _reasoning_summary_text(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("summary", "content"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str) and item.strip():
                    parts.append(item.strip())
                elif isinstance(item, dict):
                    text = item.get("text")
                    if isinstance(text, str) and text.strip():
                        parts.append(text.strip())
    return "\n\n".join(parts)


def _format_tool_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return _redact_sensitive(value.strip())
        value = parsed
    try:
        return _redact_sensitive(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))
    except (TypeError, ValueError):
        return _redact_sensitive(str(value).strip())


def _redact_sensitive(value: str) -> str:
    authorization_redacted = re.sub(
        r"(?i)\bauthorization\b\s*[:=]\s*(bearer\s+)?[A-Za-z0-9._~+/=-]{6,}",
        "Authorization=<redacted>",
        value,
    )
    bearer_redacted = re.sub(r"(?i)(bearer|token)\s+[A-Za-z0-9._~+/=-]{16,}", r"\1 <redacted>", authorization_redacted)
    return re.sub(
        r'''(?i)\b(authorization|api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|cookie|password|secret)\b\s*[":=]+\s*"?([^\s,;'"}]+)''',
        r"\1=<redacted>",
        bearer_redacted,
    )


def _short_text(value: str, limit: int = 96) -> str:
    collapsed = " ".join(value.split())
    if len(collapsed) <= limit:
        return collapsed
    return f"{collapsed[:limit - 1]}..."


def _content_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    parts: list[str] = []
    for part in value:
        if not isinstance(part, dict):
            continue
        text = part.get("text")
        if isinstance(text, str):
            parts.append(text)
    return "\n".join(parts)


def _extract_user_message_attachments(content: str) -> tuple[str, list[dict[str, str]]]:
    lines = content.splitlines()
    first_content_index = next((index for index, line in enumerate(lines) if line.strip()), None)
    if first_content_index is None:
        return content, []
    header = lines[first_content_index].strip().lstrip("#").strip()
    if header != "Files mentioned by the user:":
        return _strip_unreadable_image_notices(content).strip(), []

    attachments: list[dict[str, str]] = []
    index = first_content_index + 1
    while index < len(lines):
        line = lines[index].strip()
        if line.lstrip("#").strip() == "My request for Codex:":
            index += 1
            break
        if line.endswith(":"):
            name = line[:-1].strip()
            index += 1
            while index < len(lines) and not lines[index].strip():
                index += 1
            if index < len(lines):
                raw_path = lines[index].strip()
                if _looks_like_attachment_path(raw_path):
                    attachments.append(_attachment_from_path(name, raw_path))
        index += 1

    if index >= len(lines):
        clean_content = ""
    else:
        clean_content = "\n".join(lines[index:])
    clean_content = _strip_unreadable_image_notices(clean_content).strip()
    return clean_content, attachments


def _looks_like_attachment_path(value: str) -> bool:
    normalized = value.replace("\\", "/")
    return (
        (len(normalized) >= 3 and normalized[1] == ":" and normalized[2] == "/")
        or normalized.startswith("/mnt/")
        or normalized.startswith("//wsl.localhost/")
        or normalized.startswith("//wsl$/")
    )


def _attachment_from_path(name: str, raw_path: str) -> dict[str, str]:
    wsl_path = _windows_path_to_wsl(raw_path)
    attachment_name = name or Path(wsl_path).name or "attachment"
    kind = "image" if _looks_like_image_path(raw_path) or _looks_like_image_path(wsl_path) else "file"
    return {
        "path": wsl_path,
        "name": attachment_name,
        "kind": kind,
        "uri": _attachment_uri(raw_path, wsl_path),
    }


def _looks_like_image_path(value: str) -> bool:
    return Path(value.replace("\\", "/")).suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def _attachment_uri(raw_path: str, wsl_path: str) -> str:
    windows_path = _wsl_mnt_path_to_windows(wsl_path) or raw_path
    normalized = windows_path.replace("\\", "/")
    if len(normalized) >= 3 and normalized[1] == ":" and normalized[2] == "/":
        return "file:///" + quote(normalized, safe="/:")
    if normalized.startswith("//"):
        return "file:" + quote(normalized, safe="/:")
    return ""


def _wsl_mnt_path_to_windows(value: str) -> str | None:
    normalized = value.replace("\\", "/")
    if normalized.startswith("/mnt/") and len(normalized) >= 8 and normalized[6] == "/":
        drive = normalized[5].upper()
        return f"{drive}:/{normalized[7:]}"
    return None


def _strip_unreadable_image_notices(value: str) -> str:
    return re.sub(r"Codex could not read the local image at `[^`]+`:.*?(?=Codex could not read the local image at `|$)", "", value, flags=re.DOTALL).strip()


def _tail_lines(path: Path, max_bytes: int = 512 * 1024) -> list[str]:
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            offset = max(0, size - max_bytes)
            handle.seek(offset)
            data = handle.read(max_bytes)
    except OSError:
        return []
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if offset > 0 and lines:
        return lines[1:]
    return lines


def _clean_title(value: str | None) -> str:
    if not value:
        return ""
    text = " ".join(value.split())
    if len(text) > 80:
        return text[:77].rstrip() + "..."
    return text


def _windows_path_to_wsl(value: str) -> str:
    if os.name == "nt":
        return value.replace("\\", "/")
    if len(value) >= 3 and value[1] == ":" and value[2] in {"\\", "/"} and value[0].isalpha():
        drive = value[0].lower()
        rest = value[3:].replace("\\", "/").lstrip("/")
        return f"/mnt/{drive}/{rest}"
    return value


def _path_key(path: Path) -> str:
    text = str(path)
    if text.startswith("/mnt/") and len(text) > 6 and text[6] == "/":
        return text.lower()
    return text
