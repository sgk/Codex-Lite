from __future__ import annotations

import asyncio
import json
import re
import shutil
import sqlite3
import tempfile
from dataclasses import replace
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from codex_lite_daemon.app_server import SERVER_REQUEST_ID_KEY, AppServerClient, AppServerClientPool, AppServerNotification
from codex_lite_daemon.app_services import AppServerRunService, AppServerRuntimeSettings, AppServerThreadService, AppServerUsageService, _content_with_attachment_summary, _inline_activity_image, _is_reasoning_delta_notification, _merge_messages, _notification_details, _notification_summary, _reasoning_delta, _reasoning_item_id, _recover_truncated_local_conclusions
from codex_lite_daemon.automation_service import AutomationService, _run_due_automations
from codex_lite_daemon.codex_state import CodexStateService
from codex_lite_daemon.config import Config, default_config
from codex_lite_daemon.db import Database
from codex_lite_daemon.dynamic_tools import CREATE_AUTOMATION_TOOL, SET_TITLE_TOOL, CodexLiteDynamicTools
from codex_lite_daemon.errors import AppError
from codex_lite_daemon.main import _attachment_path_to_wsl, _model_list_out, create_app, message_page
from codex_lite_daemon.remote_gateway import RemoteGateway, _remote_attachments, _remote_history
import codex_lite_daemon.process_env as process_env
import codex_lite_daemon.deepseek as deepseek
import codex_lite_daemon.app_services as app_services
from codex_lite_daemon.process_env import codex_process_env
from codex_lite_daemon.run_service import EventHub
from codex_lite_daemon.runner.base import RunnerEvent
from codex_lite_daemon.runner.codex_runner import CodexRunner
from codex_lite_daemon.services import ChatService, MessageService, ProjectService
from codex_lite_daemon.transcript_import import TranscriptImportService, TranscriptSession
from codex_lite_daemon.util.ids import new_id
from codex_lite_daemon.util.time import utc_now
import codex_lite_daemon.util.time as time_util


def test_message_timestamps_keep_microseconds_and_sort_with_legacy_seconds(linux_tmp_path: Path, monkeypatch) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 9, 11, 3, 0, 0, 123456, tzinfo=timezone.utc)

    monkeypatch.setattr(time_util, "datetime", Clock)
    cfg = make_test_config(linux_tmp_path)
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    db = Database(cfg.database_path)
    db.migrate()
    try:
        projects = ProjectService(db, cfg)
        chats = ChatService(db, projects)
        messages = MessageService(db, chats)
        project_id = projects.create_project(str(project_dir))["id"]
        chat_id = chats.create_chat(project_id, "test")["id"]
        legacy = messages.insert_message(chat_id, "user", "legacy", kind="instruction")
        db.execute("UPDATE messages SET created_at = ? WHERE id = ?", ("2026-09-11T03:00:00Z", legacy["id"]))
        newer = messages.insert_message(chat_id, "user", "new", kind="instruction")
        final = messages.insert_message(chat_id, "assistant", "done", kind="conclusion")
        assert final["createdAt"] == "2026-09-11T03:00:00.123456Z"
        assert [m["id"] for m in messages.list_messages(project_id, chat_id)] == [legacy["id"], newer["id"], final["id"]]
        assert messages.list_input_history(project_id, chat_id, limit=1) == ["new"]
        page = message_page(messages.list_messages(project_id, chat_id), 10, newer["createdAt"], "")
        assert [m["id"] for m in page["messages"]] == [legacy["id"]]
    finally:
        db.close()


def test_attachment_metadata_migrates_existing_message_table(linux_tmp_path: Path) -> None:
    database_path = linux_tmp_path / "legacy.sqlite"
    with sqlite3.connect(database_path) as connection:
        connection.execute("""CREATE TABLE messages (id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, role TEXT NOT NULL,
                              content TEXT NOT NULL, run_id TEXT, created_at TEXT NOT NULL, kind TEXT NOT NULL)""")
        connection.execute("INSERT INTO messages VALUES ('old', 'old-chat', 'user', 'old text', NULL, '2026-01-01T00:00:00Z', 'instruction')")
    db = Database(database_path)
    try:
        db.migrate()
        row = db.fetchone("SELECT content, attachments_json FROM messages WHERE id = 'old'")
        assert row == {"content": "old text", "attachments_json": "[]"}
        db.migrate()
        assert db.fetchone("SELECT content, attachments_json FROM messages WHERE id = 'old'") == row
    finally:
        db.close()


@pytest.fixture
def linux_tmp_path() -> Path:
    path = Path(tempfile.mkdtemp(prefix="codex-lite-test-", dir="/tmp"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def make_test_config(tmp_path: Path) -> Config:
    base = default_config()
    return Config(
        host="127.0.0.1",
        port=8765,
        wsl_distro_name="test-distro",
        app_data_dir=tmp_path / "data",
        database_path=tmp_path / "data" / "codex-lite.db",
        run_log_dir=tmp_path / "data" / "runs",
        codex_home=tmp_path / "codex-home",
        codex_sqlite_home=tmp_path / "codex-home" / "sqlite",
        codex_path=base.codex_path,
        max_concurrent_runs=1,
        allow_mnt_c_projects=False,
        runner_mode="fake",
        permission_profile=base.permission_profile,
        approval_policy=base.approval_policy,
        model=base.model,
        auto_compact_token_limit=base.auto_compact_token_limit,
        auto_compact_token_limit_scope=base.auto_compact_token_limit_scope,
    )


def make_runtime_settings(permission_profile: str = ":danger-full-access", approval_policy: str = "never", model: str = "", reasoning_effort: str = "", approvals_reviewer: str = "user") -> AppServerRuntimeSettings:
    return AppServerRuntimeSettings(permission_profile=permission_profile, approval_policy=approval_policy, model=model, reasoning_effort=reasoning_effort, approvals_reviewer=approvals_reviewer)


@pytest.mark.asyncio
async def test_dynamic_tools_set_title_once_and_create_automation(linux_tmp_path: Path) -> None:
    cfg = make_test_config(linux_tmp_path)
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    db = Database(cfg.database_path)
    db.migrate()
    try:
        projects = ProjectService(db, cfg)
        chats = ChatService(db, projects)
        automations = AutomationService(db, projects, chats)
        project_id = projects.create_project(str(project_dir))["id"]
        chat_id = chats.create_chat(project_id, "APIのエラーを調査して修正してください")["id"]
        app_server = RecordingAppServer()
        tools = CodexLiteDynamicTools(chats, automations)
        changed_chat_ids: list[str] = []
        tools.set_change_listener(changed_chat_ids.append)

        renamed = await tools.execute(SET_TITLE_TOOL, {"title": "APIエラーの修正"}, chat_id, "thread_1", app_server)
        assert renamed.response["success"] is True
        assert chats.get_chat(project_id, chat_id)["title"] == "APIエラーの修正"
        assert app_server.requests == [("thread/name/set", {"threadId": "thread_1", "name": "APIエラーの修正"})]
        assert changed_chat_ids == [chat_id]

        duplicate = await tools.execute(SET_TITLE_TOOL, {"title": "別タイトル"}, chat_id, "thread_1", app_server)
        assert duplicate.response["success"] is True
        assert chats.get_chat(project_id, chat_id)["title"] == "APIエラーの修正"
        assert len(app_server.requests) == 1

        manual_chat_id = chats.create_chat(project_id, "仮タイトル")["id"]
        chats.update_chat(project_id, manual_chat_id, "利用者が付けたタイトル")
        protected = await tools.execute(SET_TITLE_TOOL, {"title": "自動タイトル"}, manual_chat_id, "thread_2", app_server)
        assert protected.response["success"] is True
        assert chats.get_chat(project_id, manual_chat_id)["title"] == "利用者が付けたタイトル"
        assert len(app_server.requests) == 1
        assert changed_chat_ids == [chat_id]

        created = await tools.execute(
            CREATE_AUTOMATION_TOOL,
            {
                "name": "毎朝の確認",
                "prompt": "テスト結果を確認してください。",
                "schedule_kind": "daily_time",
                "schedule_value": 570,
                "weekdays": [1, 3, 5],
                "start_minute": 540,
                "end_minute": 600,
                "enabled": True,
            },
            chat_id,
            "thread_1",
            app_server,
        )
        assert created.response["success"] is True
        stored = automations.list_automations(project_id, chat_id)
        assert [(item["name"], item["scheduleKind"], item["intervalMinutes"]) for item in stored] == [("毎朝の確認", "daily_time", 570)]
        assert (stored[0]["weekdays"], stored[0]["startMinute"], stored[0]["endMinute"]) == ([1, 3, 5], 540, 600)
        assert changed_chat_ids == [chat_id, chat_id]
    finally:
        db.close()


@pytest.mark.asyncio
async def test_thread_start_registers_codex_lite_dynamic_tools(linux_tmp_path: Path) -> None:
    class StartingAppServer(RecordingAppServer):
        async def request(self, method: str, params: dict) -> dict:
            self.requests.append((method, params))
            if method == "thread/start":
                return {"thread": {"id": "thread_1", "sessionId": "thread_1", "createdAt": 1789628737, "updatedAt": 1789628737}}
            return {}

    cfg = make_test_config(linux_tmp_path)
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    db = Database(cfg.database_path)
    db.migrate()
    try:
        projects = ProjectService(db, cfg)
        chats = ChatService(db, projects)
        messages = MessageService(db, chats)
        automations = AutomationService(db, projects, chats)
        project_id = projects.create_project(str(project_dir))["id"]
        app_server = StartingAppServer()
        transcripts = TranscriptImportService(cfg, projects, chats)
        tools = CodexLiteDynamicTools(chats, automations)
        service = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings(), dynamic_tools=tools)  # type: ignore[arg-type]

        await service.create_chat(project_id, "仮タイトル")

        start_params = app_server.requests[0][1]
        assert start_params["developerInstructions"] == tools.developer_instructions
        assert {item["name"] for item in start_params["dynamicTools"]} >= {SET_TITLE_TOOL, CREATE_AUTOMATION_TOOL}
    finally:
        db.close()


def test_codex_runner_prefers_explicit_path_then_wsl_login_path(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path_codex = linux_tmp_path / "bin" / "codex"
    explicit_codex = linux_tmp_path / "explicit" / "codex"
    for path in (path_codex, explicit_codex):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")

    cfg = make_test_config(linux_tmp_path)
    cfg = Config(
        **{
            **cfg.__dict__,
            "codex_path": str(explicit_codex),
        }
    )
    runner = CodexRunner(cfg)
    monkeypatch.setattr("codex_lite_daemon.runner.codex_runner.codex_search_path", lambda: "/wsl/login/bin:/usr/bin")

    def fake_which(name: str, *, path: str | None = None) -> str | None:
        assert name == "codex"
        assert path == "/wsl/login/bin:/usr/bin"
        return str(path_codex)

    monkeypatch.setattr("codex_lite_daemon.runner.codex_runner.shutil.which", fake_which)

    candidates = runner._candidate_paths()

    assert candidates == [str(explicit_codex), str(path_codex)]


def test_app_server_command_enables_auto_compaction(linux_tmp_path: Path) -> None:
    cfg = make_test_config(linux_tmp_path)
    client = AppServerClient(cfg, CodexRunner(cfg))

    args = client._command_args("/opt/codex")

    assert args == [
        "/opt/codex",
        "-c",
        "model_auto_compact_token_limit=100000",
        "-c",
        'model_auto_compact_token_limit_scope="body_after_prefix"',
        "app-server",
        "--listen",
        "stdio://",
    ]
    native = AppServerClient(cfg, CodexRunner(cfg), "windows-openai")
    assert native._command_args("codex.exe")[1:5] == args[1:5]
    assert 'forced_login_method="chatgpt"' in native._command_args("codex.exe")


@pytest.mark.asyncio
async def test_app_server_prepare_initializes_and_restores_idle_lifecycle(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = AppServerClient(make_test_config(linux_tmp_path), CodexRunner(make_test_config(linux_tmp_path)))
    calls: list[str] = []

    async def ensure_started() -> None:
        calls.append("started")

    monkeypatch.setattr(client, "ensure_started", ensure_started)
    monkeypatch.setattr(client, "_cancel_idle_shutdown", lambda: calls.append("cancel-idle"))
    monkeypatch.setattr(client, "_schedule_idle_shutdown", lambda: calls.append("schedule-idle"))

    await client.prepare()

    assert calls == ["started", "schedule-idle"]


@pytest.mark.asyncio
async def test_app_server_diagnostic_request_does_not_start_stopped_process(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = AppServerClient(make_test_config(linux_tmp_path), CodexRunner(make_test_config(linux_tmp_path)))
    started = False

    async def ensure_started() -> None:
        nonlocal started
        started = True

    monkeypatch.setattr(client, "ensure_started", ensure_started)

    with pytest.raises(AppError) as exc:
        await client.request_if_running("thread/read", {"threadId": "thread_1"})

    assert exc.value.code == "app_server_not_running"
    assert started is False


def test_app_server_command_can_disable_auto_compaction(linux_tmp_path: Path) -> None:
    cfg = make_test_config(linux_tmp_path)
    cfg = Config(**{**cfg.__dict__, "auto_compact_token_limit": 0})
    client = AppServerClient(cfg, CodexRunner(cfg))

    args = client._command_args("/opt/codex")

    assert args == ["/opt/codex", "app-server", "--listen", "stdio://"]


@pytest.mark.asyncio
async def test_app_server_routes_server_requests_instead_of_dropping_their_ids(linux_tmp_path: Path) -> None:
    cfg = make_test_config(linux_tmp_path)
    client = AppServerClient(cfg, CodexRunner(cfg))
    stdout = asyncio.StreamReader()
    stdout.feed_data(
        (
            json.dumps(
                {
                    "id": 41,
                    "method": "item/commandExecution/requestApproval",
                    "params": {"threadId": "thread_1", "turnId": "turn_1", "command": "do work"},
                }
            )
            + "\n"
        ).encode("utf-8")
    )
    stdout.feed_eof()
    client._process = SimpleNamespace(stdout=stdout)  # type: ignore[assignment]
    queue = client.subscribe_queue()

    await client._read_stdout()

    notification = queue.get_nowait()
    assert notification.method == "item/commandExecution/requestApproval"
    assert notification.params[SERVER_REQUEST_ID_KEY] == 41
    assert notification.params["command"] == "do work"


@pytest.mark.asyncio
async def test_app_server_routes_notifications_to_only_the_matching_run(linux_tmp_path: Path) -> None:
    cfg = make_test_config(linux_tmp_path)
    client = AppServerClient(cfg, CodexRunner(cfg))
    stdout = asyncio.StreamReader()
    for thread_id, turn_id in (("thread_1", "turn_1"), ("thread_2", "turn_2")):
        stdout.feed_data(
            (
                json.dumps(
                    {
                        "method": "item/started",
                        "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": f"item_{turn_id}"}},
                    }
                )
                + "\n"
            ).encode("utf-8")
        )
    stdout.feed_eof()
    client._process = SimpleNamespace(stdout=stdout)  # type: ignore[assignment]
    first = client.subscribe_queue("thread_1", "turn_1")
    second = client.subscribe_queue("thread_2", "turn_2")

    await client._read_stdout()

    assert (await first.get()).params["threadId"] == "thread_1"
    assert (await first.get()).method == "app_server/exited"
    assert first.empty()
    assert (await second.get()).params["threadId"] == "thread_2"
    assert (await second.get()).method == "app_server/exited"
    assert second.empty()


@pytest.mark.asyncio
async def test_codex_runner_resolve_uses_candidate_order(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = make_test_config(linux_tmp_path)
    runner = CodexRunner(cfg)
    candidates = ["/desktop/codex", "/path/codex", "/vscode/codex"]
    monkeypatch.setattr(runner, "_candidate_paths", lambda: candidates)

    async def fake_version(candidate: str) -> str | None:
        return f"version for {candidate}"

    monkeypatch.setattr(runner, "_try_version", fake_version)

    assert await runner.resolve() == "/desktop/codex"
    assert runner.codex_version == "version for /desktop/codex"


def test_codex_process_env_uses_safe_login_shell_values(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = make_test_config(linux_tmp_path)

    class Result:
        returncode = 0
        stdout = "__CODEX_LITE_ENV__" + json.dumps(
            {
                "PATH": "/opt/codex-lite-test/bin:/mnt/c/Windows/System32:/usr/bin",
                "SSH_AUTH_SOCK": "/tmp/ssh-agent.sock",
                "GPG_TTY": "/dev/pts/1",
                "OPENAI_API_KEY": "secret",
                "SOME_TOKEN": "secret",
                "CODEX_HOME": "/wrong",
            }
        )

    calls: list[list[str]] = []

    def fake_run(args, *rest, **kwargs):
        calls.append(args)
        return Result()

    monkeypatch.setattr(process_env, "_LOGIN_ENV", None)
    monkeypatch.setattr(process_env.subprocess, "run", fake_run)

    env = codex_process_env(cfg)

    assert env["SSH_AUTH_SOCK"] == "/tmp/ssh-agent.sock"
    assert env["GPG_TTY"] == "/dev/pts/1"
    assert env["PATH"] == "/opt/codex-lite-test/bin:/usr/bin"
    assert env["CODEX_HOME"] == str(cfg.codex_home)
    assert env["CODEX_SQLITE_HOME"] == str(cfg.codex_sqlite_home)
    assert process_env.codex_search_path() == "/opt/codex-lite-test/bin:/usr/bin"
    assert "OPENAI_API_KEY" not in env
    assert "SOME_TOKEN" not in env
    assert calls[0][1] == "-lic"


def test_codex_process_env_falls_back_when_login_shell_fails(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = make_test_config(linux_tmp_path)

    class Result:
        returncode = 1
        stdout = ""

    monkeypatch.setattr(process_env, "_LOGIN_ENV", None)
    monkeypatch.setattr(process_env.subprocess, "run", lambda *args, **kwargs: Result())

    env = codex_process_env(cfg)

    assert env["PATH"] == process_env.DEFAULT_PATH
    assert env["CODEX_HOME"] == str(cfg.codex_home)


def test_codex_process_env_loads_deepseek_key_from_user_file(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = linux_tmp_path / "home"
    secret_path = home / ".config" / "codex-lite" / "deepseek.env"
    secret_path.parent.mkdir(parents=True)
    secret_path.write_text("DEEPSEEK_API_KEY=sk-test-only\n", encoding="utf-8")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(deepseek.Path, "home", lambda: home)
    monkeypatch.setattr(process_env, "_LOGIN_ENV", {"PATH": process_env.DEFAULT_PATH})

    env = codex_process_env(make_test_config(linux_tmp_path))

    assert env["DEEPSEEK_API_KEY"] == "sk-test-only"


def test_deepseek_app_server_command_uses_responses_provider(linux_tmp_path: Path) -> None:
    cfg = make_test_config(linux_tmp_path)
    client = AppServerClient(cfg, CodexRunner(cfg))

    args = client._command_args("/opt/codex", "deepseek")

    assert 'model_provider="deepseek"' in args
    assert 'model="deepseek-v4-flash"' in args
    assert 'model_providers.deepseek.wire_api="responses"' in args
    catalog_path = cfg.app_data_dir / "deepseek-models.json"
    assert catalog_path.exists()
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    assert [model["slug"] for model in catalog["models"]] == [
        "deepseek-v4-flash",
        "deepseek-v4-pro",
        "deepseek-v4-flash-vision-exp",
    ]
    vision = catalog["models"][2]
    assert vision["input_modalities"] == ["text", "image"]
    assert vision["supports_image_detail_original"] is False


def test_app_server_pool_keeps_provider_processes_independent(linux_tmp_path: Path) -> None:
    cfg = make_test_config(linux_tmp_path)
    pool = AppServerClientPool(cfg, CodexRunner(cfg))

    openai = pool.client_for_provider("openai")
    deepseek = pool.client_for_provider("deepseek")

    assert openai is not deepseek
    assert openai.provider == "openai"
    assert deepseek.provider == "deepseek"
    assert 'model_provider="deepseek"' in deepseek._command_args("/opt/codex")
    assert 'model_provider="deepseek"' not in openai._command_args("/opt/codex")


def test_deepseek_codex_home_links_primary_global_agents_files(linux_tmp_path: Path) -> None:
    cfg = make_test_config(linux_tmp_path)
    deepseek_home = cfg.app_data_dir / "deepseek-codex-home"
    cfg = Config(
        **{
            **cfg.__dict__,
            "deepseek_codex_home": deepseek_home,
            "deepseek_codex_sqlite_home": deepseek_home / "sqlite",
        }
    )
    cfg.codex_home.mkdir(parents=True)
    (cfg.codex_home / "AGENTS.md").write_text("shared agents\n", encoding="utf-8")
    (cfg.codex_home / "AGENTS.override.md").write_text("shared override\n", encoding="utf-8")
    client = AppServerClient(cfg, CodexRunner(cfg), "deepseek")

    client._prepare_codex_home()

    for name in ("AGENTS.md", "AGENTS.override.md"):
        linked = deepseek_home / name
        assert linked.is_symlink()
        assert linked.resolve() == (cfg.codex_home / name).resolve()
    assert (deepseek_home / "sqlite").is_dir()


def test_deepseek_codex_home_preserves_existing_agents_file(linux_tmp_path: Path) -> None:
    cfg = make_test_config(linux_tmp_path)
    deepseek_home = cfg.app_data_dir / "deepseek-codex-home"
    cfg = Config(
        **{
            **cfg.__dict__,
            "deepseek_codex_home": deepseek_home,
            "deepseek_codex_sqlite_home": deepseek_home / "sqlite",
        }
    )
    cfg.codex_home.mkdir(parents=True)
    (cfg.codex_home / "AGENTS.md").write_text("primary\n", encoding="utf-8")
    deepseek_home.mkdir(parents=True)
    provider_agents = deepseek_home / "AGENTS.md"
    provider_agents.write_text("provider-specific\n", encoding="utf-8")
    client = AppServerClient(cfg, CodexRunner(cfg), "deepseek")

    client._prepare_codex_home()

    assert not provider_agents.is_symlink()
    assert provider_agents.read_text(encoding="utf-8") == "provider-specific\n"


@pytest.mark.asyncio
async def test_app_server_client_closes_after_idle_run_window(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = make_test_config(linux_tmp_path)
    client = AppServerClient(cfg, CodexRunner(cfg), "deepseek")
    closed = False

    async def fake_close() -> None:
        nonlocal closed
        closed = True
        client._idle_shutdown_task = None

    monkeypatch.setattr(type(client), "is_running", property(lambda self: True))
    monkeypatch.setattr(client, "close", fake_close)
    async def can_close() -> bool:
        return True
    monkeypatch.setattr(client, "_can_close_idle", can_close)
    client.IDLE_SHUTDOWN_SECONDS = 0.01

    await client.release_run()
    await asyncio.sleep(0.03)

    assert closed is True


def test_model_list_adds_configured_deepseek_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deepseek, "deepseek_api_key_configured", lambda: True)

    result = _model_list_out(["gpt-5.6-sol"], {}, "", dynamic=True)

    assert "gpt-5.6-sol" in result["availableModels"]
    assert "gpt-6-astra" in result["availableModels"]
    assert result["reasoningEffortsByModel"]["gpt-6-astra"] == ["low", "medium", "high", "xhigh", "max"]
    assert "deepseek-v4-flash" in result["availableModels"]
    assert "deepseek-v4-pro" in result["availableModels"]
    assert "deepseek-v4-flash-vision-exp" in result["availableModels"]
    assert result["reasoningEffortsByModel"]["deepseek-v4-flash"] == ["low", "high", "max"]
    assert result["reasoningEffortsByModel"]["deepseek-v4-pro"] == ["low", "high", "max"]
    assert result["reasoningEffortsByModel"]["deepseek-v4-flash-vision-exp"] == ["low", "high", "max"]


def test_app_server_progress_notifications_have_readable_summaries() -> None:
    assert _notification_summary(AppServerNotification("exec_command_begin", {"command": "dotnet build windows/CodexLite.sln"})) == "コマンドを開始しました: dotnet build windows/CodexLite.sln"
    assert _notification_summary(AppServerNotification("exec_command_output_delta", {"stream": "stdout", "delta": "x"})) == "コマンド出力: stdout"
    assert _notification_summary(AppServerNotification("exec_command_end", {"exitCode": 0})) == "コマンドが終了しました: exit 0"
    assert _notification_summary(AppServerNotification("mcp_tool_call_begin", {"name": "filesystem.read"})) == "ファイルを読み取っています"
    assert _notification_summary(AppServerNotification("item/tool_call_begin", {"item": {"type": "read_file", "path": "README.md"}})) == "ファイルを読み取っています: README.md"
    assert _notification_summary(AppServerNotification("item/tool_call_end", {"item": {"type": "write_file", "path": "README.md"}})) == "ファイルを編集しました: README.md"
    assert _notification_summary(AppServerNotification("apply_patch_begin", {"path": "windows/CodexLite/MainWindow.xaml"})) == "ファイルを編集しています: windows/CodexLite/MainWindow.xaml"
    assert _notification_summary(AppServerNotification("exec_command_begin", {"arguments": {"cmd": "git status --short"}})) == "コマンドを開始しました: git status --short"
    assert _notification_summary(AppServerNotification("exec_command_begin", {"cmd": "git", "args": ["status", "--short"]})) == "コマンドを開始しました: git status --short"
    assert _notification_summary(AppServerNotification("exec_command_begin", {"command": {"cmd": "bash", "args": ["-lc", "git status --short"]}})) == "コマンドを開始しました: bash -lc 'git status --short'"
    assert _notification_summary(AppServerNotification("exec_command_begin", {"arguments": "{\"cmd\":\"dotnet\",\"args\":[\"build\",\"windows/CodexLite.sln\"]}"})) == "コマンドを開始しました: dotnet build windows/CodexLite.sln"
    assert _notification_summary(AppServerNotification("mcp_tool_call_begin", {"name": "filesystem.read", "arguments": {"path": "AGENTS.md"}})) == "ファイルを読み取っています: AGENTS.md"
    assert _notification_summary(AppServerNotification("mcp_tool_call_end", {"name": "filesystem.write", "arguments": "{\"path\":\"notes.md\"}"})) == "ファイルを編集しました: notes.md"
    assert _notification_summary(AppServerNotification("exec_command_begin", {"command": "curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz' https://example.test"})) == "コマンドを開始しました: curl -H 'Authorization=<redacted>' https://example.test"


def test_reasoning_delta_notifications_are_identified_and_read_without_fallback() -> None:
    notification = AppServerNotification("item/reasoning/textDelta", {"itemId": "reasoning-1", "delta": "考"})

    assert _is_reasoning_delta_notification(notification)
    assert _reasoning_delta(notification) == "考"
    assert _reasoning_item_id(notification) == "reasoning-1"
    assert not _is_reasoning_delta_notification(AppServerNotification("item/reasoning/started", {"itemId": "reasoning-1"}))
    assert _reasoning_delta(AppServerNotification("item/reasoning/textDelta", {"delta": 42})) == ""


def test_app_server_progress_notification_details_include_output_and_redact_secrets() -> None:
    assert _notification_details(AppServerNotification("exec_command_output_delta", {"stream": "stdout", "delta": "line one\nline two\n"})) == "line one\nline two\n"
    details = _notification_details(
        AppServerNotification(
            "mcp_tool_call_begin",
            {"name": "example.tool", "arguments": {"path": "README.md", "api_key": "do-not-show"}},
        )
    )
    assert '"path": "README.md"' in details
    assert '"api_key": "<redacted>"' in details
    assert "do-not-show" not in details


def test_clipboard_attachment_summary_hides_path() -> None:
    summary = _content_with_attachment_summary(
        "確認して",
        [
            {"name": "clipboard-20260713-174210-abcd.png", "path": "/mnt/c/Users/sgk/AppData/Local/CodexLite/attachments/clipboard-20260713-174210-abcd.png"},
            {"name": "note.txt", "path": "/home/sgk/project/note.txt"},
        ],
    )

    assert summary == "確認して\n\nAttachments:\n- clipboard-20260713-174210-abcd.png\n- note.txt: /home/sgk/project/note.txt"


def test_attachment_path_to_wsl_converts_windows_and_wsl_unc_paths() -> None:
    assert _attachment_path_to_wsl(r"C:\Users\sgk\note.txt") == "/mnt/c/Users/sgk/note.txt"
    assert _attachment_path_to_wsl("//wsl.localhost/Ubuntu-24.04/home/sgk/note.txt") == "/home/sgk/note.txt"
    assert _attachment_path_to_wsl("/home/sgk/note.txt") == "/home/sgk/note.txt"


def test_merge_messages_dedupes_adjacent_same_text_at_same_second_and_sorts_by_time() -> None:
    transcript_messages = [
        {"id": "assistant", "role": "assistant", "content": "done", "createdAt": "2026-06-30T03:04:58.9215662+00:00"},
        {"id": "user-transcript", "role": "user", "content": "確認して", "createdAt": "2026-06-30T03:04:40.0758495+00:00"},
    ]
    local_messages = [
        {
            "id": "user-local",
            "role": "user",
            "content": "確認して",
            "createdAt": "2026-06-30T03:04:40Z",
        }
    ]

    merged = _merge_messages(transcript_messages, local_messages)

    assert [message["id"] for message in merged] == ["user-transcript", "assistant"]


def test_merge_messages_keeps_same_text_at_different_seconds() -> None:
    transcript_messages = [
        {"id": "user-transcript", "role": "user", "content": "確認して", "createdAt": "2026-06-30T03:04:41Z"},
    ]
    local_messages = [
        {"id": "user-local", "role": "user", "content": "確認して", "createdAt": "2026-06-30T03:04:40Z"},
    ]

    merged = _merge_messages(transcript_messages, local_messages)

    assert [message["id"] for message in merged] == ["user-local", "user-transcript"]


def test_merge_messages_skips_exact_same_id() -> None:
    transcript_messages = [
        {"id": "msg-1", "role": "user", "content": "確認して", "createdAt": "2026-06-30T03:04:40Z"},
    ]
    local_messages = [
        {"id": "msg-1", "role": "user", "content": "確認して", "createdAt": "2026-06-30T03:04:41Z"},
    ]

    merged = _merge_messages(transcript_messages, local_messages)

    assert [message["id"] for message in merged] == ["msg-1"]


def test_merge_messages_keeps_repeated_automation_prompts() -> None:
    transcript_messages = [
        {"id": "assistant-1", "role": "assistant", "content": "done 1", "createdAt": "2026-06-30T03:00:10Z"},
        {"id": "assistant-2", "role": "assistant", "content": "done 2", "createdAt": "2026-06-30T03:10:10Z"},
    ]
    local_messages = [
        {"id": "automation-1", "role": "user", "content": "定期確認してください", "createdAt": "2026-06-30T03:00:00Z"},
        {"id": "automation-2", "role": "user", "content": "定期確認してください", "createdAt": "2026-06-30T03:10:00Z"},
    ]

    merged = _merge_messages(transcript_messages, local_messages)

    assert [message["id"] for message in merged] == ["automation-1", "assistant-1", "automation-2", "assistant-2"]


def test_merge_messages_preserves_repeated_transcript_prompts_without_local_echoes() -> None:
    transcript_messages = [
        {"id": "user-transcript-1", "role": "user", "content": "確認して", "createdAt": "2026-06-30T03:00:00Z"},
        {"id": "user-transcript-2", "role": "user", "content": "確認して", "createdAt": "2026-06-30T03:10:00Z"},
    ]
    local_messages = [
        {"id": "user-local-1", "role": "user", "content": "確認して", "createdAt": "2026-06-30T03:00:00Z"},
        {"id": "user-local-2", "role": "user", "content": "確認して", "createdAt": "2026-06-30T03:10:00Z"},
    ]

    merged = _merge_messages(transcript_messages, local_messages)

    assert [message["id"] for message in merged] == ["user-transcript-1", "user-transcript-2"]


def test_recover_truncated_local_conclusion_from_nearby_transcript() -> None:
    transcript_messages = [
        {
            "id": "assistant-transcript",
            "role": "assistant",
            "kind": "conclusion",
            "content": "回答の全文です。続きを含みます。",
            "createdAt": "2026-08-15T14:39:49.982Z",
        }
    ]
    local_messages = [
        {
            "id": "assistant-local",
            "role": "assistant",
            "kind": "conclusion",
            "runId": "run-1",
            "content": "回答の全文です。続",
            "createdAt": "2026-08-15T14:39:51Z",
        }
    ]

    recovered = _recover_truncated_local_conclusions(transcript_messages, local_messages)

    assert recovered[0]["id"] == "assistant-local"
    assert recovered[0]["content"] == "回答の全文です。続きを含みます。"


def test_does_not_replace_local_conclusion_with_unrelated_transcript() -> None:
    transcript_messages = [
        {
            "id": "assistant-transcript",
            "role": "assistant",
            "kind": "conclusion",
            "content": "別の回答です。",
            "createdAt": "2026-08-15T14:39:50Z",
        }
    ]
    local_messages = [
        {
            "id": "assistant-local",
            "role": "assistant",
            "kind": "conclusion",
            "runId": "run-1",
            "content": "現在の回答です。",
            "createdAt": "2026-08-15T14:39:51Z",
        }
    ]

    recovered = _recover_truncated_local_conclusions(transcript_messages, local_messages)

    assert recovered == local_messages


def test_message_page_returns_latest_and_before_cursor() -> None:
    messages = [
        {"id": f"msg_{index}", "createdAt": f"2026-06-27T00:00:0{index}Z", "content": str(index)}
        for index in range(5)
    ]

    latest = message_page(messages, limit=2, before_created_at=None, before_id=None)
    older = message_page(messages, limit=2, before_created_at="2026-06-27T00:00:03Z", before_id="msg_3")

    assert latest["totalCount"] == 5
    assert latest["hasMoreBefore"] is True
    assert [message["id"] for message in latest["messages"]] == ["msg_3", "msg_4"]
    assert older["hasMoreBefore"] is True
    assert [message["id"] for message in older["messages"]] == ["msg_1", "msg_2"]


@pytest.mark.asyncio
async def test_event_hub_late_subscriber_stops_after_terminal_history() -> None:
    hub = EventHub()
    await hub.publish("run_1", "status", {"status": "running"})
    await hub.publish("run_1", "done", {"status": "succeeded"})

    events = []
    async for item in hub.subscribe("run_1"):
        events.append(item["event"])

    assert events == ["status", "done"]


@pytest.mark.asyncio
async def test_event_hub_notifies_catalog_only_for_run_lifecycle() -> None:
    hub = EventHub()
    changed_run_ids: list[str] = []
    hub.set_lifecycle_listener(changed_run_ids.append)

    await hub.publish("run_1", "progress", {"summary": "thinking"})
    await hub.publish("run_1", "status", {"status": "running"})
    await hub.publish("run_1", "output", {"text": "partial"})
    await hub.publish("run_1", "done", {"status": "succeeded"})

    assert changed_run_ids == ["run_1", "run_1"]


@pytest.mark.asyncio
async def test_event_hub_replays_persisted_events_after_recreation(linux_tmp_path: Path) -> None:
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    now = utc_now()
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    db.execute(
        "INSERT INTO projects(id, name, path, created_at, updated_at) VALUES ('project_1', 'demo', ?, ?, ?)",
        (str(project_dir), now, now),
    )
    db.execute(
        "INSERT INTO chats(id, project_id, title, created_at, updated_at) VALUES ('chat_1', 'project_1', 'demo', ?, ?)",
        (now, now),
    )
    db.execute("INSERT INTO runs(id, chat_id, status) VALUES ('run_1', 'chat_1', 'running')")
    first_hub = EventHub(db)
    first_hub.MAX_PERSISTED_EVENTS_PER_RUN = 2
    terminal_persistence: list[int] = []
    first_hub.set_lifecycle_listener(lambda _run_id: terminal_persistence.append(
        int((db.fetchone("SELECT COUNT(*) AS count FROM run_events WHERE run_id = 'run_1' AND event = 'done'") or {}).get("count") or 0)
    ))
    await first_hub.publish("run_1", "status", {"status": "running"})
    await first_hub.publish("run_1", "progress", {"summary": "working"})
    await first_hub.publish("run_1", "progress", {"summary": "burst"})
    assert [item["sequence"] for item in first_hub.replay_history("run_1", 0)] == [1, 2, 3]
    await first_hub.publish("run_1", "done", {"status": "succeeded"})
    assert db.fetchone("SELECT COUNT(*) AS count FROM run_events WHERE run_id = 'run_1'") == {"count": 4}
    assert terminal_persistence[-1] == 1

    recreated_hub = EventHub(db)
    events = []
    async for item in recreated_hub.subscribe("run_1", after_sequence=1):
        events.append((item["sequence"], item["event"], item["data"]))

    assert [(seq, kind) for seq, kind, _ in events] == [(2, "progress"), (3, "progress"), (4, "done")]
    assert events[0][2]["summary"] == "working"
    assert events[2][2]["status"] == "succeeded"
    assert [item["sequence"] for item in recreated_hub.replay_history("run_1", 0)] == [1, 2, 3, 4]
    for sequence, _, data in events:
        assert data["eventSequence"] == sequence
        assert data["runId"] == "run_1"
        assert data["occurredAt"]
    assert recreated_hub.replay_history("run_1") == first_hub.replay_history("run_1")
    db.close()


@pytest.mark.asyncio
async def test_transcript_index_does_not_infer_title_from_history_text(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    sessions = cfg.codex_home / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "title.jsonl").write_text(
        json_line({"type": "session_meta", "payload": {"id": "thr_title", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}})
        + json_line({"type": "event_msg", "payload": {"type": "user_message", "message": "<user_instructions>ignore this</user_instructions>"}})
        + json_line({"type": "event_msg", "payload": {"type": "user_message", "message": "Generate a concise UI title for this task."}})
        + json_line({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Indexed chat title"}]}}),
        encoding="utf-8",
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats)

    session = transcripts._read_transcript_session(sessions / "title.jsonl")

    assert session is not None
    assert session.title == "New Chat"
    db.close()


@pytest.mark.asyncio
async def test_transcript_index_uses_late_history_only_for_timestamp(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    sessions = cfg.codex_home / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "late-title.jsonl").write_text(
        json_line({"timestamp": "2026-06-27T00:00:00Z", "type": "session_meta", "payload": {"id": "thr_late", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}})
        + json_line({"timestamp": "2026-06-27T00:00:01Z", "type": "event_msg", "payload": {"type": "user_message", "message": "Initial task"}})
        + json_line({"timestamp": "2026-06-27T00:00:02Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Long assistant answer"}]}})
        + json_line({"timestamp": "2026-06-27T00:00:03Z", "type": "event_msg", "payload": {"type": "user_message", "message": "Final follow-up task"}}),
        encoding="utf-8",
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats)

    session = transcripts._read_transcript_session(sessions / "late-title.jsonl")

    assert session is not None
    assert session.title == "New Chat"
    assert session.timestamp == "2026-06-27T00:00:03Z"
    db.close()


@pytest.mark.asyncio
async def test_health_and_diagnostics(linux_tmp_path: Path) -> None:
    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        health = await client.get("/health")
        assert health.status_code == 200
        assert health.json()["ok"] is True

        diagnostics = await client.get("/diagnostics")
        assert diagnostics.status_code == 200
        body = diagnostics.json()
        assert "auth" not in str(body).lower()
        assert body["databaseFileExists"] is True
        assert body["permissionProfile"] == ":danger-full-access"
        assert body["activeRunIds"] == []
        assert body["activeRuns"] == []

        send_readiness = await client.post("/send/prepare", json={"model": "deepseek-v4-flash"})
        assert send_readiness.status_code == 200
        assert send_readiness.json() == {"ready": True, "provider": "deepseek"}

        shutdown = await client.post("/shutdown")
        assert shutdown.status_code == 200
        assert shutdown.json()["ok"] is True


def test_chat_restart_flag_is_persisted_until_cleared(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    project = projects.create_project(str(project_dir))
    chat = chats.create_chat(project["id"], "restart")
    db.execute("INSERT INTO runs(id, chat_id, status) VALUES ('restart-source', ?, 'running')", (chat["id"],))

    assert chats.mark_resume_on_start(["restart-source", "restart-source"]) == 1
    pending = chats.list_resume_on_start()
    assert pending == [
        {
            "chat_id": chat["id"],
            "project_id": project["id"],
            "resume_requested_at": pending[0]["resume_requested_at"],
            "resume_run_id": "restart-source",
        }
    ]

    chats.clear_resume_on_start(chat["id"])
    assert chats.list_resume_on_start() == []
    # Cleanup of an older run must not erase a newer shutdown marker.
    db.execute("INSERT INTO runs(id, chat_id, status) VALUES ('newer-source', ?, 'running')", (chat["id"],))
    chats.mark_resume_on_start(["newer-source"])
    chats.clear_resume_on_start(chat["id"], run_id="restart-source")
    assert chats.list_resume_on_start()[0]["resume_run_id"] == "newer-source"
    chats.clear_resume_on_start(chat["id"], run_id="newer-source")
    assert chats.list_resume_on_start() == []
    db.close()


@pytest.mark.asyncio
async def test_restart_flag_sends_continue_only_once(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project = (await client.post("/projects", json={"path": str(project_dir)})).json()
        chat = (await client.post(f"/projects/{project['id']}/chats", json={"title": "restart"})).json()
        app.state.db.execute("INSERT INTO runs(id, chat_id, status, terminal_reason) VALUES ('restart-source', ?, 'failed', 'daemon_restarted')", (chat["id"],))
        app.state.db.execute(
            "UPDATE chats SET resume_on_start = 1, resume_requested_at = ?, resume_run_id = 'restart-source' WHERE id = ?",
            (utc_now(), chat["id"]),
        )

        resumed = await client.post("/runs/resume-after-app-restart")
        repeated = await client.post("/runs/resume-after-app-restart")
        messages = (await client.get(f"/projects/{project['id']}/chats/{chat['id']}/messages")).json()

        assert resumed.status_code == 200
        assert len(resumed.json()["resumed"]) == 1
        assert resumed.json()["pendingCount"] == 0
        assert repeated.json()["resumed"] == []
        assert [message["content"] for message in messages if message["kind"] == "instruction"] == ["つづけて"]


@pytest.mark.asyncio
@pytest.mark.parametrize("completion", ["succeeded", "conclusion", "cancelled", "legacy", "later_success"])
async def test_restart_skips_completed_or_unidentified_conversations(linux_tmp_path: Path, completion: str) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project = (await client.post("/projects", json={"path": str(project_dir)})).json()
        chat = (await client.post(f"/projects/{project['id']}/chats", json={"title": "restart"})).json()
        db = app.state.db
        db.execute("INSERT INTO runs(id, chat_id, status) VALUES ('original', ?, 'running')", (chat["id"],))
        assert app.state.remote_gateway.chats.mark_resume_on_start(["original"]) == 1
        if completion in {"succeeded", "cancelled"}:
            db.execute("UPDATE runs SET status = ? WHERE id = 'original'", (completion,))
        elif completion == "conclusion":
            app.state.runs.messages.insert_message(chat["id"], "assistant", "finished", run_id="original", kind="conclusion")
        elif completion == "legacy":
            db.execute("UPDATE chats SET resume_run_id = NULL WHERE id = ?", (chat["id"],))
        else:
            db.execute("INSERT INTO runs(id, chat_id, status) VALUES ('newer', ?, 'succeeded')", (chat["id"],))
        response = await client.post("/runs/resume-after-app-restart")
        assert response.json() == {"resumed": [], "failed": [], "pendingCount": 0}
        assert db.fetchone("SELECT COUNT(*) AS n FROM messages WHERE chat_id = ? AND role = 'user'", (chat["id"],))["n"] == 0


@pytest.mark.asyncio
async def test_restart_prepare_ignores_final_but_keeps_later_instruction(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project = (await client.post("/projects", json={"path": str(project_dir)})).json()
        chat = (await client.post(f"/projects/{project['id']}/chats", json={"title": "restart"})).json()
        app.state.db.execute("INSERT INTO runs(id, chat_id, status) VALUES ('original', ?, 'running')", (chat["id"],))
        monkeypatch.setattr(app.state.runs, "list_run_diagnostics", lambda: [{"id": "original", "chatId": chat["id"], "status": "running"}])
        messages = app.state.runs.messages
        messages.insert_message(chat["id"], "user", "work", run_id="original", kind="instruction")
        messages.insert_message(chat["id"], "assistant", "progress", run_id="original", kind="work")
        assert (await client.post("/runs/prepare-app-restart")).json() == {"markedCount": 1}
        messages.insert_message(chat["id"], "assistant", "finished", run_id="original", kind="conclusion")
        assert (await client.post("/runs/prepare-app-restart")).json() == {"markedCount": 0}
        assert (await client.post("/runs/resume-after-app-restart")).json()["pendingCount"] == 0
        # Deliberately identical timestamps still preserve the actual order.
        messages.insert_message(chat["id"], "user", "additional work", run_id="original", kind="instruction")
        app.state.db.execute("UPDATE messages SET created_at = '2026-10-26T00:00:00Z' WHERE run_id = 'original'")
        assert (await client.post("/runs/prepare-app-restart")).json() == {"markedCount": 1}
        app.state.db.execute("UPDATE runs SET status = 'failed', terminal_reason = 'daemon_restarted' WHERE id = 'original'")
        monkeypatch.setattr(app.state.runs, "list_run_diagnostics", lambda: [])
        assert len((await client.post("/runs/resume-after-app-restart")).json()["resumed"]) == 1


@pytest.mark.asyncio
async def test_windows_restart_keeps_the_accepted_model_and_effort(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(replace(make_test_config(linux_tmp_path), runner_mode="app-server"))
    gateway = app.state.remote_gateway
    project = gateway.projects.create_project(str(linux_tmp_path))
    chat = gateway.chats.create_chat(project["id"], "Windows restart")
    app.state.db.execute(
        "INSERT INTO runs(id, chat_id, status, provider, accepted_model, accepted_reasoning_effort) VALUES ('native-original', ?, 'running', 'windows-openai', 'windows-openai:test', 'xhigh')",
        (chat["id"],),
    )
    assert gateway.chats.mark_resume_on_start(["native-original"]) == 1
    app.state.db.execute("UPDATE runs SET status = 'failed', terminal_reason = 'daemon_restarted' WHERE id = 'native-original'")
    calls = []

    async def submit(*args, **kwargs):
        calls.append((args, kwargs))
        return {"runId": "new", "status": "running"}

    monkeypatch.setattr(gateway.app_runs, "submit_message", submit)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/runs/resume-after-app-restart")
        assert len(response.json()["resumed"]) == 1
        repeated = await client.post("/runs/resume-after-app-restart")
        assert repeated.json()["resumed"] == []
    assert calls == [((project["id"], chat["id"], "つづけて"), {
        "requested_model": "windows-openai:test", "requested_effort": "xhigh", "request_id": "resume:native-original",
    })]


@pytest.mark.asyncio
async def test_startup_completion_does_not_clear_a_new_shutdown_marker(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    app = create_app(make_test_config(linux_tmp_path))
    gateway = app.state.remote_gateway
    project = gateway.projects.create_project(str(project_dir))
    chat = gateway.chats.create_chat(project["id"], "restart")
    started = asyncio.Event()
    release = asyncio.Event()

    async def delayed_start(*args):
        started.set()
        await release.wait()

    monkeypatch.setattr(gateway.app_runs, "_start_message_run_reserved", delayed_start)
    try:
        receipt = await gateway.app_runs.submit_message(project["id"], chat["id"], "work")
        await started.wait()
        assert gateway.chats.mark_resume_on_start([receipt["runId"]]) == 1
        task = gateway.app_runs._submission_tasks[receipt["runId"]]
        release.set()
        await task
        assert gateway.chats.list_resume_on_start()[0]["resume_run_id"] == receipt["runId"]
        gateway.app_runs._finish_run_row(receipt["runId"], "succeeded")
        assert gateway.chats.list_resume_on_start() == []
    finally:
        release.set()
        await gateway.app_runs.close_submissions()
        await gateway.app_runs.flush_events()


@pytest.mark.asyncio
async def test_restart_marker_is_cleared_by_app_server_completion(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    app = create_app(make_test_config(linux_tmp_path))
    gateway = app.state.remote_gateway
    project = gateway.projects.create_project(str(project_dir))
    chat = gateway.chats.create_chat(project["id"], "restart")
    app.state.db.execute("INSERT INTO runs(id, chat_id, status) VALUES ('original', ?, 'running')", (chat["id"],))
    assert gateway.chats.mark_resume_on_start(["original"]) == 1
    gateway.app_runs._finish_run_row("original", "succeeded", reason="turn_completed:completed")
    assert gateway.chats.list_resume_on_start() == []


@pytest.mark.asyncio
async def test_restart_does_not_send_to_a_still_running_daemon(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project = (await client.post("/projects", json={"path": str(project_dir)})).json()
        chat = (await client.post(f"/projects/{project['id']}/chats", json={"title": "restart"})).json()
        app.state.db.execute("INSERT INTO runs(id, chat_id, status) VALUES ('original', ?, 'running')", (chat["id"],))
        app.state.remote_gateway.chats.mark_resume_on_start(["original"])
        monkeypatch.setattr(app.state.runs, "list_run_diagnostics", lambda: [{"id": "original", "chatId": chat["id"], "status": "running"}])
        assert (await client.post("/runs/resume-after-app-restart")).json() == {"resumed": [], "failed": [], "pendingCount": 1}


@pytest.mark.asyncio
async def test_active_chat_is_marked_before_app_restart(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project = (await client.post("/projects", json={"path": str(project_dir)})).json()
        chat = (await client.post(f"/projects/{project['id']}/chats", json={"title": "restart"})).json()

        started = await client.post(
            f"/projects/{project['id']}/chats/{chat['id']}/messages",
            json={"content": "long work"},
        )
        prepared = await client.post("/runs/prepare-app-restart")

        assert started.status_code == 200
        assert prepared.json() == {"markedCount": 1}
        flagged = app.state.db.fetchone("SELECT resume_on_start FROM chats WHERE id = ?", (chat["id"],))
        assert flagged is not None
        assert flagged["resume_on_start"] == 1


@pytest.mark.asyncio
async def test_automation_follows_the_saved_chat_execution_environment(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = replace(make_test_config(linux_tmp_path), runner_mode="app-server", wsl_distro_name="TestDistro")
    app = create_app(cfg)
    gateway = app.state.remote_gateway
    project = gateway.projects.create_project(str(linux_tmp_path))
    chat = gateway.chats.create_chat(project["id"], "Scheduled")
    base = f"/projects/{project['id']}/chats/{chat['id']}"
    calls = []

    async def submit(*args, **kwargs):
        calls.append((args, kwargs))
        return {"runId": "mocked", "status": "running"}

    monkeypatch.setattr(gateway.app_runs, "submit_message", submit)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        async def prepare_native():
            return None

        monkeypatch.setattr(app.state.app_server.client_for_provider("windows-openai"), "prepare", prepare_native)
        native_chat = await client.post(f"/projects/{project['id']}/chats", json={
            "title": "Native first", "windowsExecution": True, "windowsModel": "native", "windowsEffort": "xhigh",
        })
        assert native_chat.status_code == 200
        assert gateway.chats.get_windows_execution(native_chat.json()["id"]) == {
            "enabled": True, "model": "native", "reasoningEffort": "xhigh",
        }
        automation = (await client.post(base + "/automations", json={
            "name": "schedule", "prompt": "scheduled task", "interval_minutes": 30,
        })).json()
        assert automation["executionEnvironment"] == "chat"
        automation_url = base + f"/automations/{automation['id']}"
        run = automation_url + "/run"
        assert (await client.get(base + "/settings")).json()["windowsExecution"] is None
        assert (await client.post(run)).status_code == 200
        setting = {"enabled": True, "model": "native", "reasoningEffort": "xhigh"}
        assert (await client.patch(base + "/windows-execution", json=setting)).json() == setting
        assert (await client.get(base + "/settings")).json()["windowsExecution"] == setting
        assert (await client.post(run)).status_code == 200
        assert (await client.patch(automation_url, json={"execution_environment": "mac"})).status_code == 422
        assert (await client.patch(automation_url, json={"execution_environment": "wsl"})).json()["executionEnvironment"] == "wsl"
        assert (await client.post(run)).status_code == 200
        app.state.db.execute("INSERT INTO runs(id, chat_id, status) VALUES ('busy', ?, 'queued')", (chat["id"],))
        assert (await client.patch(base + "/windows-execution", json=setting | {"enabled": False})).status_code == 409
        app.state.db.execute("DELETE FROM runs WHERE id = 'busy'")
        assert (await client.patch(base + "/windows-execution", json=setting | {"enabled": False})).status_code == 200
        assert (await client.patch(automation_url, json={"execution_environment": "windows"})).json()["executionEnvironment"] == "windows"
        assert (await client.post(run)).status_code == 200
        assert (await client.get(base + "/settings")).json()["windowsExecution"]["enabled"] is False
        assert (await client.patch(automation_url, json={"execution_environment": "chat"})).json()["executionEnvironment"] == "chat"
        assert (await client.post(run)).status_code == 200

    assert [kwargs for _, kwargs in calls] == [
        {"requested_model": cfg.model},
        {"requested_model": "windows-openai:native", "requested_effort": "xhigh", "remember_execution": False},
        {"requested_model": cfg.model},
        {"requested_model": "windows-openai:native", "requested_effort": "xhigh", "remember_execution": False},
        {"requested_model": cfg.model},
    ]
    assert all(args == (project["id"], chat["id"], "scheduled task") for args, _ in calls)


@pytest.mark.asyncio
async def test_chat_automation_crud(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project = (await client.post("/projects", json={"path": str(project_dir)})).json()
        chat = (await client.post(f"/projects/{project['id']}/chats", json={"title": "daily"})).json()
        prompt = "## Check\n\n- build\n- test\n\nReport with `git status`."

        chats_before = (await client.get(f"/projects/{project['id']}/chats")).json()
        assert chats_before[0]["hasAutomation"] is False
        assert chats_before[0]["hasEnabledAutomation"] is False
        revision_before = (await client.get("/remote/v1/catalog?includeHistory=false")).json()["revision"]

        created = await client.post(
            f"/projects/{project['id']}/chats/{chat['id']}/automations",
            json={"name": "check", "prompt": f"\n{prompt}\n", "interval_minutes": 5, "enabled": True},
        )
        assert created.status_code == 200
        automation = created.json()
        assert automation["chatId"] == chat["id"]
        assert automation["prompt"] == prompt
        assert automation["enabled"] is True
        assert automation["nextRunAt"] is not None
        assert (automation["weekdays"], automation["startMinute"], automation["endMinute"]) == (list(range(1, 8)), 0, 1439)

        chats_after_create = (await client.get(f"/projects/{project['id']}/chats")).json()
        assert chats_after_create[0]["hasAutomation"] is True
        assert chats_after_create[0]["hasEnabledAutomation"] is True
        fetched_after_create = (await client.get(f"/projects/{project['id']}/chats/{chat['id']}")).json()
        assert fetched_after_create["hasAutomation"] is True
        assert fetched_after_create["hasEnabledAutomation"] is True
        revision_after_create = (await client.get("/remote/v1/catalog?includeHistory=false")).json()["revision"]
        assert revision_after_create > revision_before

        listed = (await client.get(f"/projects/{project['id']}/chats/{chat['id']}/automations")).json()
        assert [item["id"] for item in listed] == [automation["id"]]
        assert listed[0]["prompt"] == prompt

        updated = await client.patch(
            f"/projects/{project['id']}/chats/{chat['id']}/automations/{automation['id']}",
            json={"prompt": "Line 1\r\n\r\nLine 2", "enabled": False},
        )
        assert updated.status_code == 200
        assert updated.json()["prompt"] == "Line 1\n\nLine 2"
        assert updated.json()["enabled"] is False
        assert updated.json()["nextRunAt"] is None
        chats_after_disable = (await client.get(f"/projects/{project['id']}/chats")).json()
        assert chats_after_disable[0]["hasAutomation"] is True
        assert chats_after_disable[0]["hasEnabledAutomation"] is False
        revision_after_disable = (await client.get("/remote/v1/catalog?includeHistory=false")).json()["revision"]
        assert revision_after_disable > revision_after_create

        deleted = await client.delete(f"/projects/{project['id']}/chats/{chat['id']}/automations/{automation['id']}")
        assert deleted.status_code == 204
        assert (await client.get(f"/projects/{project['id']}/chats/{chat['id']}/automations")).json() == []
        chats_after_delete = (await client.get(f"/projects/{project['id']}/chats")).json()
        assert chats_after_delete[0]["hasAutomation"] is False
        assert chats_after_delete[0]["hasEnabledAutomation"] is False
        revision_after_delete = (await client.get("/remote/v1/catalog?includeHistory=false")).json()["revision"]
        assert revision_after_delete > revision_after_disable


@pytest.mark.asyncio
async def test_chat_automation_supports_hourly_minute_and_daily_time(linux_tmp_path: Path) -> None:
    app = create_app(make_test_config(linux_tmp_path))
    project_path = linux_tmp_path / "project"
    project_path.mkdir()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project = (await client.post("/projects", json={"path": str(project_path), "name": "project"})).json()
        chat = (await client.post(f"/projects/{project['id']}/chats", json={"title": "automation schedules"})).json()

        hourly = (
            await client.post(
                f"/projects/{project['id']}/chats/{chat['id']}/automations",
                json={"name": "hourly", "prompt": "check", "schedule_kind": "hourly_minute", "interval_minutes": 15, "enabled": True},
            )
        ).json()
        assert hourly["scheduleKind"] == "hourly_minute"
        assert hourly["intervalMinutes"] == 15
        assert hourly["nextRunAt"] is not None

        daily = (
            await client.patch(
                f"/projects/{project['id']}/chats/{chat['id']}/automations/{hourly['id']}",
                json={"schedule_kind": "daily_time", "interval_minutes": 9 * 60 + 30},
            )
        ).json()
        assert daily["scheduleKind"] == "daily_time"
        assert daily["intervalMinutes"] == 570
        assert daily["nextRunAt"] is not None

        invalid = await client.patch(
            f"/projects/{project['id']}/chats/{chat['id']}/automations/{hourly['id']}",
            json={"schedule_kind": "hourly_minute", "interval_minutes": 60},
        )
        assert invalid.status_code == 400

        url = f"/projects/{project['id']}/chats/{chat['id']}/automations/{hourly['id']}"
        restricted = await client.patch(url, json={"weekdays": [5, 1], "start_minute": 600, "end_minute": 720})
        assert restricted.status_code == 200
        assert restricted.json()["weekdays"] == [1, 5]
        assert restricted.json()["startMinute"] == 600
        assert restricted.json()["endMinute"] == 720
        assert restricted.json()["nextRunAt"] is None  # 09:30 cannot match 10:00–12:00.
        for patch in ({"weekdays": []}, {"weekdays": [True]}, {"weekdays": [8]}, {"end_minute": 1440}):
            assert (await client.patch(url, json=patch)).status_code == 400
        adjusted = (await client.patch(url, json={"start_minute": 540})).json()
        assert adjusted["weekdays"] == [1, 5]
        assert adjusted["endMinute"] == 720
        assert adjusted["nextRunAt"] is not None


@pytest.mark.asyncio
async def test_chat_automation_rejects_archived_chat(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project = (await client.post("/projects", json={"path": str(project_dir)})).json()
        chat = (await client.post(f"/projects/{project['id']}/chats", json={"title": "daily"})).json()

        archive = await client.post(f"/projects/{project['id']}/chats/{chat['id']}/archive")
        assert archive.status_code == 200

        created = await client.post(
            f"/projects/{project['id']}/chats/{chat['id']}/automations",
            json={"name": "check", "prompt": "check status", "interval_minutes": 5, "enabled": True},
        )

        assert created.status_code == 409
        assert created.json()["error"]["code"] == "automation_chat_archived"


@pytest.mark.asyncio
async def test_chat_automation_due_run_uses_existing_chat(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    automations = AutomationService(db, projects, chats)
    project = projects.create_project(str(project_dir))
    chat = chats.create_chat(project["id"], "daily")
    prompt = "## Check\n\n- status\n- tests"
    automation = automations.create_automation(project["id"], chat["id"], "check", prompt, 5, enabled=True, execution_environment="windows")
    db.execute("UPDATE automations SET next_run_at = ? WHERE id = ?", ("2026-01-01T00:00:00Z", automation["id"]))

    class RecordingRunner:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, str, str]] = []

        async def start_message_run(self, project_id: str, chat_id: str, content: str, *, execution_environment: str) -> dict:
            self.calls.append((project_id, chat_id, content, execution_environment))
            return {"id": "run_1"}

    runner = RecordingRunner()

    await _run_due_automations(automations, runner)

    assert runner.calls == [(project["id"], chat["id"], prompt, "windows")]
    row = db.fetchone("SELECT running, enabled, last_run_at, next_run_at, last_error FROM automations WHERE id = ?", (automation["id"],))
    assert row is not None
    assert row["running"] == 0
    assert row["enabled"] == 1
    assert row["last_run_at"] is not None
    assert row["next_run_at"] is not None
    assert row["last_error"] is None
    db.close()


@pytest.mark.asyncio
async def test_automation_run_wakes_remote_catalog_after_run_registration(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    app = create_app(make_test_config(linux_tmp_path))
    runner_started = asyncio.Event()
    release_runner = asyncio.Event()

    class BlockingRunner:
        async def run(self, _prompt: str, _project_path: str):
            runner_started.set()
            await release_runner.wait()
            yield RunnerEvent("stdout", "done")

    app.state.runs.runner = BlockingRunner()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project = (await client.post("/projects", json={"path": str(project_dir)})).json()
        chat = (await client.post(f"/projects/{project['id']}/chats", json={"title": "daily"})).json()
        automation = (
            await client.post(
                f"/projects/{project['id']}/chats/{chat['id']}/automations",
                json={"name": "check", "prompt": "check status", "interval_minutes": 5, "enabled": True},
            )
        ).json()
        revision_before = (await client.get("/remote/v1/catalog-revision")).json()["revision"]

        response = await client.post(f"/projects/{project['id']}/chats/{chat['id']}/automations/{automation['id']}/run")
        assert response.status_code == 200
        run_id = response.json()["run"]["runId"]
        await asyncio.wait_for(runner_started.wait(), timeout=1)
        revision_after = (await client.get("/remote/v1/catalog-revision")).json()["revision"]
        catalog = (await client.get("/remote/v1/catalog?includeHistory=false")).json()

        assert revision_after > revision_before
        remote_chat = catalog["projects"][0]["chats"][0]
        assert remote_chat["status"] == "running"
        assert remote_chat["activeRunId"] == run_id

        active_task = app.state.runs.active_runs[run_id].task
        release_runner.set()
        await active_task


@pytest.mark.asyncio
async def test_chat_automation_run_now_updates_next_run(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project = (await client.post("/projects", json={"path": str(project_dir)})).json()
        chat = (await client.post(f"/projects/{project['id']}/chats", json={"title": "daily"})).json()
        automation = (
            await client.post(
                f"/projects/{project['id']}/chats/{chat['id']}/automations",
                json={"name": "check", "prompt": "check status", "interval_minutes": 5, "enabled": True},
            )
        ).json()

        run = await client.post(f"/projects/{project['id']}/chats/{chat['id']}/automations/{automation['id']}/run")

        assert run.status_code == 200
        body = run.json()
        assert body["automation"]["enabled"] is True
        assert body["automation"]["running"] is False
        assert body["automation"]["lastRunAt"] is not None
        assert body["automation"]["nextRunAt"] is not None
        assert body["run"] is not None
        assert body["run"]["runId"]


@pytest.mark.asyncio
async def test_saved_unselected_subscription_model_can_send_with_default(linux_tmp_path: Path) -> None:
    cfg = make_test_config(linux_tmp_path)
    cfg.app_data_dir.mkdir(parents=True, exist_ok=True)
    (cfg.app_data_dir / "settings.json").write_text('{"model":"openai:select"}', encoding="utf-8")
    app = create_app(cfg)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get("/settings")).json()["model"] == ""
            for body in ({}, {"model": ""}, {"model": "openai:select"}):
                ready = await client.post("/send/prepare", json=body)
                assert ready.json() == {"ready": True, "provider": "openai"}
            assert (await client.post("/send/prepare", json={"model": "opencode:"})).status_code == 422
            assert (await client.patch("/settings", json={"model": "openai:select"})).json()["model"] == ""
    finally:
        app.state.db.close()


@pytest.mark.asyncio
async def test_runtime_settings_endpoint(linux_tmp_path: Path) -> None:
    cfg = make_test_config(linux_tmp_path)
    app = create_app(cfg)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        initial = await client.get("/settings")
        assert initial.status_code == 200
        assert initial.json()["permissionProfile"] == ":danger-full-access"
        assert initial.json()["approvalPolicy"] == "never"
        assert initial.json()["approvalsReviewer"] == "user"
        assert initial.json()["model"] == ""
        assert initial.json()["reasoningEffort"] == ""
        assert initial.json()["recentModelReasoningChoices"] == []
        assert "gpt-5.6-luna" in initial.json()["availableModels"]

        models = await client.get("/models")
        assert models.status_code == 200
        assert models.json()["dynamic"] is False
        assert "gpt-5.6-sol" in models.json()["availableModels"]

        updated = await client.patch("/settings", json={"permissionProfile": ":workspace", "approvalPolicy": "on-request", "approvalsReviewer": "auto_review", "model": "gpt-5-codex", "reasoningEffort": "high"})
        assert updated.status_code == 200
        assert updated.json()["permissionProfile"] == ":workspace"
        assert updated.json()["approvalPolicy"] == "on-request"
        assert updated.json()["approvalsReviewer"] == "auto_review"
        assert updated.json()["model"] == "gpt-5-codex"
        assert updated.json()["reasoningEffort"] == "high"
        assert updated.json()["recentModelReasoningChoices"][0] == {"model": "gpt-5-codex", "reasoningEffort": "high"}

        invalid = await client.patch("/settings", json={"permissionProfile": "invalid"})
        assert invalid.status_code == 400
        assert invalid.json()["error"]["code"] == "validation_error"

        invalid_approval = await client.patch("/settings", json={"approvalPolicy": "invalid"})
        assert invalid_approval.status_code == 400
        assert invalid_approval.json()["error"]["code"] == "validation_error"

        invalid_reviewer = await client.patch("/settings", json={"approvalsReviewer": "invalid"})
        assert invalid_reviewer.status_code == 400
        assert invalid_reviewer.json()["error"]["code"] == "validation_error"

    restarted = create_app(cfg)
    async with AsyncClient(transport=ASGITransport(app=restarted), base_url="http://test") as client:
        persisted = await client.get("/settings")
        assert persisted.status_code == 200
        assert persisted.json()["permissionProfile"] == ":workspace"
        assert persisted.json()["approvalPolicy"] == "on-request"
        assert persisted.json()["approvalsReviewer"] == "auto_review"
        assert persisted.json()["model"] == "gpt-5-codex"
        assert persisted.json()["reasoningEffort"] == "high"
        assert persisted.json()["recentModelReasoningChoices"][0] == {"model": "gpt-5-codex", "reasoningEffort": "high"}


@pytest.mark.asyncio
async def test_remote_gateway_exposes_sanitized_catalog_and_idempotent_send(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "remote-project"
    project_dir.mkdir()
    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project = (await client.post("/projects", json={"path": str(project_dir), "name": "Remote"})).json()
        chat = (await client.post(f"/projects/{project['id']}/chats", json={"title": "Outside"})).json()

        catalog = (await client.get("/remote/v1/catalog")).json()
        assert catalog["revision"] == 2
        del catalog["revision"]
        assert catalog == {
            "selectedProjectId": None,
            "selectedChatId": None,
            "projects": [
                {
                    "id": project["id"],
                    "name": "Remote",
                    "chats": [
                            {
                                "id": chat["id"],
                                "title": "Outside",
                                "status": "idle",
                                "updatedAt": chat["updatedAt"],
                                "historyRevision": f"artifact-links-v3|{chat['updatedAt']}|0||0||0",
                                "latestMessageVersion": "",
                                "history": [],
                                "hasAutomation": False,
                                "hasEnabledAutomation": False,
                            }
                    ],
                }
            ],
        }
        assert str(project_dir) not in json.dumps(catalog)

        metadata_catalog = (await client.get("/remote/v1/catalog?includeHistory=false")).json()
        assert "history" not in metadata_catalog["projects"][0]["chats"][0]
        history = await client.get(f"/remote/v1/projects/{project['id']}/chats/{chat['id']}/history")
        assert history.status_code == 200
        assert history.json() == {"history": []}

        initial_history_revision = metadata_catalog["projects"][0]["chats"][0]["historyRevision"]
        app.state.db.execute(
            "INSERT INTO runs(id, chat_id, status, started_at, finished_at, revision) VALUES ('history-revision-run', ?, 'succeeded', ?, ?, 1)",
            (chat["id"], chat["updatedAt"], chat["updatedAt"]),
        )
        app.state.db.execute(
            "INSERT INTO run_events(run_id, sequence, event, data_json, created_at) VALUES ('history-revision-run', 1, 'progress', '{}', ?)",
            (chat["updatedAt"],),
        )
        changed_metadata = (await client.get("/remote/v1/catalog?includeHistory=false")).json()
        assert changed_metadata["projects"][0]["chats"][0]["historyRevision"] != initial_history_revision
        assert changed_metadata["projects"][0]["chats"][0]["latestMessageVersion"] == ""

        app.state.remote_gateway.app_threads.messages.insert_message(chat["id"], "assistant", "保存済み結論", kind="conclusion")
        desktop_chat = (await client.get(f"/projects/{project['id']}/chats/{chat['id']}")).json()
        remote_catalog = (await client.get("/remote/v1/catalog?includeHistory=false")).json()
        version = desktop_chat["latestMessageVersion"]
        assert version
        assert remote_catalog["projects"][0]["chats"][0]["latestMessageVersion"] == version

        body = {
            "operation": "send_message",
            "payload": {"projectId": project["id"], "chatId": chat["id"], "content": "remote hello"},
        }
        first = await client.post("/remote/v1/tasks/task-1/execute", json=body)
        repeated = await client.post("/remote/v1/tasks/task-1/execute", json=body)
        assert first.status_code == 200
        assert repeated.status_code == 200
        assert repeated.json() == first.json()
        current_revision = (await client.get("/remote/v1/catalog-revision")).json()["revision"]
        assert current_revision > 2

        forbidden = await client.post(
            "/remote/v1/tasks/task-2/execute",
            json={"operation": "read_file", "payload": {"path": "secret"}},
        )
        assert forbidden.status_code == 400
        assert forbidden.json()["error"]["code"] == "remote_operation_not_allowed"


@pytest.mark.asyncio
async def test_remote_catalog_exposes_active_desktop_run_without_progress_body(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project_dir = linux_tmp_path / "active-remote-project"
    project_dir.mkdir()
    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project = (await client.post("/projects", json={"path": str(project_dir), "name": "Active"})).json()
        chat = (await client.post(f"/projects/{project['id']}/chats", json={"title": "Running"})).json()
        app.state.remote_gateway.use_app_server = True
        monkeypatch.setattr(app.state.remote_gateway.app_runs, "list_active_runs", lambda: [{
            "id": "run-desktop-1",
            "chatId": chat["id"],
            "status": "running",
            "eventSequence": 17,
            "reasoning": "must not be exposed",
        }])

        catalog = (await client.get("/remote/v1/catalog?includeHistory=false")).json()

    remote_chat = catalog["projects"][0]["chats"][0]
    assert remote_chat["status"] == "running"
    assert remote_chat["activeRunId"] == "run-desktop-1"
    assert remote_chat["activeRunEventSequence"] == 17
    assert "reasoning" not in remote_chat


@pytest.mark.asyncio
async def test_remote_catalog_does_not_import_unregistered_project_candidates(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(make_test_config(linux_tmp_path))
    remote_gateway = app.state.remote_gateway

    def fail_if_called() -> None:
        raise AssertionError("Remote catalog must not register unregistered transcript projects")

    monkeypatch.setattr(remote_gateway.transcript_import, "import_project_candidates", fail_if_called)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/remote/v1/catalog")

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_catalog_revision_http_wait_parses_required_integer_and_blocks(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(make_test_config(linux_tmp_path))
    gateway = app.state.remote_gateway
    original_wait = gateway.wait_catalog_revision
    received = []

    async def bounded_wait(after_revision):
        received.append(after_revision)
        return await original_wait(after_revision, timeout_seconds=0.05)

    monkeypatch.setattr(gateway, "wait_catalog_revision", bounded_wait)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        revision = (await client.get("/remote/v1/catalog-revision")).json()["revision"]
        pending = asyncio.create_task(client.get(f"/remote/v1/catalog-revision/wait?after={revision}"))
        await asyncio.sleep(0.01)
        assert received == [revision]
        assert type(received[0]) is int
        assert not pending.done()
        gateway.mark_catalog_changed()
        response = await pending
        assert response.status_code == 200
        assert response.json() == {"revision": revision + 1}

        # An unchanged revision must also wait for the long-poll timeout.
        pending = asyncio.create_task(client.get(f"/remote/v1/catalog-revision/wait?after={revision + 1}"))
        await asyncio.sleep(0.01)
        assert not pending.done()
        assert (await pending).json() == {"revision": revision + 1}
        invalid = await client.get("/remote/v1/catalog-revision/wait?after=invalid")
        assert invalid.status_code == 422
        assert len(received) == 2


@pytest.mark.asyncio
async def test_remote_catalog_preserves_desktop_order_and_reports_sync_priority(linux_tmp_path: Path) -> None:
    app = create_app(make_test_config(linux_tmp_path))
    remote_gateway = app.state.remote_gateway
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        projects = []
        chats = []
        for name in ("one", "two", "three"):
            project_dir = linux_tmp_path / name
            project_dir.mkdir()
            project = (await client.post("/projects", json={"path": str(project_dir), "name": name})).json()
            projects.append(project)
            chats.append((await client.post(f"/projects/{project['id']}/chats", json={"title": f"{name}-first"})).json())
            second_chat = (await client.post(f"/projects/{project['id']}/chats", json={"title": f"{name}-second"})).json()
            if name == "one":
                first_project_second_chat_id = second_chat["id"]

        selected_project = projects[1]
        selected_chat = chats[1]
        priority = await client.post(
            "/remote/v1/sync-priority",
            json={
                "selectedProjectId": selected_project["id"],
                "selectedChatId": selected_chat["id"],
                "projectOrder": [projects[2]["id"], projects[0]["id"], projects[1]["id"]],
                "chatOrder": {projects[0]["id"]: [first_project_second_chat_id, chats[0]["id"]]},
            },
        )
        assert priority.status_code == 200
        first_revision = priority.json()["revision"]

        unchanged_priority = await client.post(
            "/remote/v1/sync-priority",
            json={
                "selectedProjectId": selected_project["id"],
                "selectedChatId": selected_chat["id"],
                "projectOrder": [projects[2]["id"], projects[0]["id"], projects[1]["id"]],
                "chatOrder": {projects[0]["id"]: [first_project_second_chat_id, chats[0]["id"]]},
            },
        )
        assert unchanged_priority.status_code == 200
        assert unchanged_priority.json()["revision"] == first_revision
        assert (await client.get("/remote/v1/catalog-revision")).json() == {"revision": first_revision}

        selection_only = await client.post(
            "/remote/v1/sync-priority",
            json={
                "selectedProjectId": projects[0]["id"],
                "selectedChatId": chats[0]["id"],
                "projectOrder": [projects[2]["id"], projects[0]["id"], projects[1]["id"]],
                "chatOrder": {projects[0]["id"]: [first_project_second_chat_id, chats[0]["id"]]},
            },
        )
        assert selection_only.status_code == 200
        assert selection_only.json()["revision"] == first_revision

        wait_for_change = asyncio.create_task(remote_gateway.wait_catalog_revision(first_revision, timeout_seconds=1))
        await asyncio.sleep(0)
        message = await client.post(
            f"/projects/{projects[0]['id']}/chats/{chats[0]['id']}/messages",
            json={"content": "sync this message"},
        )
        assert message.status_code == 200
        assert await wait_for_change > first_revision

        catalog = (await client.get("/remote/v1/catalog")).json()
        assert [project["id"] for project in catalog["projects"]] == [
            projects[2]["id"], projects[0]["id"], projects[1]["id"],
        ]
        assert catalog["projects"][1]["chats"][0]["id"] == first_project_second_chat_id
        assert catalog["selectedProjectId"] == projects[0]["id"]
        assert catalog["selectedChatId"] == chats[0]["id"]


async def test_remote_catalog_resolves_subagent_to_same_project_chat(linux_tmp_path: Path) -> None:
    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        async def make_project(name):
            directory = linux_tmp_path / name
            directory.mkdir()
            return (await client.post("/projects", json={"path": str(directory)})).json()["id"]

        async def make_chat(project_id, title):
            return (await client.post(f"/projects/{project_id}/chats", json={"title": title})).json()["id"]

        project = await make_project("project")
        other_project = await make_project("other")
        parent = await make_chat(project, "Parent")
        child = await make_chat(project, "Child")
        external = await make_chat(other_project, "External")
        app.state.db.execute("UPDATE chats SET codex_session_id = ? WHERE id = ?", ("parent-thread", parent))
        app.state.db.execute("UPDATE chats SET parent_thread_id = ? WHERE id IN (?, ?)", ("parent-thread", child, external))
        response = await client.get("/remote/v1/catalog?includeHistory=false")
        assert response.status_code == 200
        chats = {chat["id"]: chat for item in response.json()["projects"] for chat in item["chats"]}
        assert chats[child]["parentChatId"] == parent
        assert "parentChatId" not in chats[parent]
        assert "parentChatId" not in chats[external]
        assert "parentThreadId" not in chats[child]


async def test_remote_artifact_requires_a_link_in_the_chat_and_does_not_follow_symlinks(linux_tmp_path, monkeypatch):
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    report = project_dir / "report draft.md"
    report.write_text("# Report", encoding="utf-8")
    outside = linux_tmp_path / "outside.md"
    outside.write_text("outside", encoding="utf-8")
    (project_dir / "alias.md").symlink_to(outside)
    (project_dir / "diagram.png").write_bytes(b"image placeholder")
    messages = [{
        "id": "msg_report", "role": "assistant", "kind": "conclusion",
        "content": f"[Report](<{report}:1>) [Alias](alias.md) [Outside](<{outside}>) [Hidden](.git/notes.md) ![図](diagram.png) ![対象外](report.md)",
    }]
    app = create_app(make_test_config(linux_tmp_path))
    async def list_messages(project_id, chat_id):
        return messages
    monkeypatch.setattr(app.state.remote_gateway.app_threads, "list_messages", list_messages)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project = (await client.post("/projects", json={"path": str(project_dir)})).json()
        chat = (await client.post(f"/projects/{project['id']}/chats", json={"title": "Example"})).json()
        history = await client.get(f"/remote/v1/projects/{project['id']}/chats/{chat['id']}/history")
        content = history.json()["history"][0]["content"]
        references = re.findall(r"codex-artifact:([0-9a-f]{64})", content)
        assert len(references) == 3
        assert f"![図](codex-artifact:{references[2]})" in content
        assert "![対象外](report.md)" in content
        assert str(report) not in content
        assert f"[Outside](<{outside}>)" in content
        payload = {"projectId": project["id"], "chatId": chat["id"], "messageId": "msg_report"}
        async def fetch_artifact(artifact_id):
            return await client.post("/remote/v1/tasks/artifact-task/execute", json={
                "operation": "get_artifact", "payload": {**payload, "artifactId": artifact_id},
            })
        valid = await fetch_artifact(references[0])
        assert valid.status_code == 200
        assert valid.json() == {"name": "report draft.md", "dataBase64": "IyBSZXBvcnQ="}
        assert (await fetch_artifact(references[1])).status_code == 404
        assert (await fetch_artifact(references[2])).json()["name"] == "diagram.png"
        assert (await fetch_artifact("a" * 64)).status_code == 404
        report.write_bytes(b"x" * (600 * 1024 + 1))
        assert (await fetch_artifact(references[0])).status_code == 413
        assert app.state.db.fetchone("SELECT * FROM remote_tasks WHERE task_id = 'artifact-task'") is None


def test_remote_history_is_complete_and_redacted() -> None:
    history = _remote_history(
        [
            {"role": "system", "content": "internal"},
            {"role": "assistant", "kind": "analysis", "content": "private reasoning"},
            {"id": "u1", "role": "user", "content": "read /home/sgk/project", "createdAt": "2026-08-28T00:00:00Z"},
            {"id": "w1", "role": "assistant", "kind": "work", "content": "調査します", "createdAt": "2026-08-28T00:00:00.250Z"},
            {"id": "s1", "role": "status", "kind": "status", "content": "コマンドを実行しました", "activityDetails": "npm test\npassed", "activityKind": "work", "runId": "run-1", "createdAt": "2026-08-28T00:00:00.500Z"},
            {"id": "a1", "role": "assistant", "kind": "conclusion", "content": "Authorization: Bearer abcdefghijklmnop", "createdAt": "2026-08-28T00:00:01Z"},
        ],
        "/home/sgk/project",
    )
    assert [item["id"] for item in history] == ["u1", "w1", "a1"]
    assert history[0]["content"] == "read /home/sgk/project"
    assert history[1]["content"] == "調査します"
    assert history[1]["kind"] == "work"
    assert history[2]["content"] == "Authorization=<redacted>"

    content = r"Paths: `/tmp/report.md`, `C:\work\report.md`. [Web](https://example.com/home/sgk/project/docs)"
    assert _remote_history(
        [{"role": "assistant", "kind": "conclusion", "content": content}], "/home/sgk/project",
    )[0]["content"] == content

    many = _remote_history([
        {
            "id": f"message-{index}",
            "role": "status",
            "kind": "status",
            "content": "作業",
            "activityDetails": "x" * 13_000,
            "createdAt": f"2026-08-28T00:00:{index % 60:02d}Z",
        }
        for index in range(100)
    ], "")
    assert many == []


def test_remote_history_excludes_inline_image_data() -> None:
    history = _remote_history(
        [
            {
                "id": "image-status",
                "role": "status",
                "kind": "status",
                "content": "画像を確認しました",
                "activityDetails": "![画像](data:image/png;base64,aGVsbG8=)",
                "activityKind": "work",
                "runId": "run-1",
                "createdAt": "2026-09-04T00:00:00Z",
            },
            {
                "id": "user-data-url",
                "role": "user",
                "content": "data:image/jpeg;base64,aGVsbG8=",
                "createdAt": "2026-09-04T00:00:01Z",
            },
        ],
        "",
    )

    assert history == []
    assert "data:image/" not in str(history)


def test_inline_activity_image_is_project_scoped_and_data_url(linux_tmp_path: Path) -> None:
    project = linux_tmp_path / "inline-image-project"
    project.mkdir()
    image = project / "preview.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")
    rendered = _inline_activity_image({"path": str(image)}, str(project))
    assert rendered.startswith("![画像](data:image/png;base64,")
    assert _inline_activity_image({"path": str(project.parent / "preview.png")}, str(project)) == ""
    unc = "\\\\wsl.localhost\\TestDistro" + str(image).replace("/", "\\")
    assert _inline_activity_image({"path": unc}, str(project), "TestDistro") == rendered
    assert _inline_activity_image({"path": unc}, str(project), "OtherDistro") == ""


def test_remote_attachments_accept_only_agent_temporary_directory(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: linux_tmp_path))
    attachment_root = linux_tmp_path / ".local" / "share" / "codex-lite" / "remote-attachments" / "task-1"
    attachment_root.mkdir(parents=True)
    image = attachment_root / "image-1.png"
    image.write_bytes(b"png")
    document = attachment_root / "attachment-2.pdf"
    document.write_bytes(b"pdf")

    assert _remote_attachments({"attachments": [
        {"path": str(image), "name": "screen.png", "kind": "image"},
        {"path": str(document), "name": "report.pdf", "kind": "file"},
    ]}) == [
        {"path": str(image), "name": "screen.png", "kind": "image"},
        {"path": str(document), "name": "report.pdf", "kind": "file"},
    ]
    with pytest.raises(AppError, match="path is invalid"):
        _remote_attachments({"attachments": [{"path": str(linux_tmp_path / "outside.png"), "name": "outside.png"}]})


@pytest.mark.asyncio
async def test_chat_runtime_settings_are_locked_for_queued_or_active_run(linux_tmp_path: Path) -> None:
    folder = linux_tmp_path / "project"
    folder.mkdir()
    app = create_app(make_test_config(linux_tmp_path))
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            project = (await client.post("/projects", json={"path": str(folder)})).json()
            root = f"/projects/{project['id']}/chats"
            chat = (await client.post(root, json={"title": "Busy"})).json()
            other = (await client.post(root, json={"title": "Independent"})).json()
            url = f"{root}/{chat['id']}/settings"
            db = app.state.db
            db.execute("INSERT INTO runs (id, chat_id, status) VALUES (?, ?, 'queued')", ("busy", chat["id"]))
            for status in ("queued", "running"):
                db.execute("UPDATE runs SET status=? WHERE id='busy'", (status,))
                blocked = await client.patch(url, json={"model": "gpt-5-codex", "reasoningEffort": "high"})
                assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "runtime_settings_busy"
            assert (await client.get(url)).json()["model"] == ""
            assert (await client.patch(f"{root}/{other['id']}/settings", json={"reasoningEffort": "high"})).status_code == 200
            db.execute("UPDATE runs SET status='succeeded' WHERE id='busy'")
            changed = await client.patch(url, json={"model": "gpt-5-codex", "reasoningEffort": "high"})
            assert changed.status_code == 200 and changed.json()["model"] == "gpt-5-codex"
    finally:
        app.state.db.close()


@pytest.mark.asyncio
async def test_chat_runtime_settings_are_saved_per_chat(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project = (await client.post("/projects", json={"path": str(project_dir), "name": "settings"})).json()
        chat_one = (
            await client.post(
                f"/projects/{project['id']}/chats",
                json={
                    "title": "one",
                    "permissionProfile": ":workspace",
                    "approvalPolicy": "on-request",
                    "approvalsReviewer": "auto_review",
                    "model": "gpt-5.6-sol",
                    "reasoningEffort": "high",
                },
            )
        ).json()
        chat_two = (await client.post(f"/projects/{project['id']}/chats", json={"title": "two"})).json()

        one_settings = await client.get(f"/projects/{project['id']}/chats/{chat_one['id']}/settings")
        two_settings = await client.get(f"/projects/{project['id']}/chats/{chat_two['id']}/settings")
        assert one_settings.status_code == 200
        assert one_settings.json()["permissionProfile"] == ":workspace"
        assert one_settings.json()["approvalsReviewer"] == "auto_review"
        assert one_settings.json()["model"] == "gpt-5.6-sol"
        assert one_settings.json()["reasoningEffort"] == "high"
        assert two_settings.json()["permissionProfile"] == ":danger-full-access"
        assert two_settings.json()["model"] == ""

        updated = await client.patch(
            f"/projects/{project['id']}/chats/{chat_two['id']}/settings",
            json={
                "permissionProfile": ":read-only",
                "approvalPolicy": "on-failure",
                "approvalsReviewer": "user",
                "model": "deepseek-v4-flash",
                "reasoningEffort": "max",
            },
        )
        assert updated.status_code == 200
        assert updated.json()["model"] == "deepseek-v4-flash"
        assert updated.json()["recentModelReasoningChoices"][0] == {"model": "deepseek-v4-flash", "reasoningEffort": "max"}
        assert (await client.get(f"/projects/{project['id']}/chats/{chat_one['id']}/settings")).json()["model"] == "gpt-5.6-sol"
        assert (await client.get(f"/projects/{project['id']}/chats/{chat_two['id']}/settings")).json()["model"] == "deepseek-v4-flash"

    restarted = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=restarted), base_url="http://test") as client:
        recent = (await client.get("/settings")).json()["recentModelReasoningChoices"]
        assert recent[0] == {"model": "deepseek-v4-flash", "reasoningEffort": "max"}
        assert recent[1] == {"model": "gpt-5.6-sol", "reasoningEffort": "high"}


@pytest.mark.asyncio
async def test_app_server_mode_does_not_start_app_server_during_lifespan(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def record_start(self) -> None:  # type: ignore[no-untyped-def]
        calls.append("start")

    async def record_close(self) -> None:  # type: ignore[no-untyped-def]
        calls.append("close")

    monkeypatch.setattr("codex_lite_daemon.app_server.AppServerClient.ensure_started", record_start)
    monkeypatch.setattr("codex_lite_daemon.app_server.AppServerClient.close", record_close)
    base_cfg = make_test_config(linux_tmp_path)
    cfg = base_cfg.__class__(**(base_cfg.__dict__ | {"runner_mode": "app-server"}))
    app = create_app(cfg)

    async with app.router.lifespan_context(app):
        assert calls == []

    assert calls == ["close"]


@pytest.mark.asyncio
async def test_fake_mode_does_not_start_app_server_during_lifespan(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def record_start(self) -> None:  # type: ignore[no-untyped-def]
        calls.append("start")

    async def record_close(self) -> None:  # type: ignore[no-untyped-def]
        calls.append("close")

    monkeypatch.setattr("codex_lite_daemon.app_server.AppServerClient.ensure_started", record_start)
    monkeypatch.setattr("codex_lite_daemon.app_server.AppServerClient.close", record_close)
    app = create_app(make_test_config(linux_tmp_path))

    async with app.router.lifespan_context(app):
        assert calls == []

    assert calls == ["close"]


@pytest.mark.asyncio
async def test_create_project_does_not_import_transcript_chats_automatically(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    sessions = cfg.codex_home / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "session.jsonl").write_text(
        json_line({"type": "session_meta", "payload": {"id": "thr_auto", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}})
        + json_line({"type": "event_msg", "payload": {"type": "user_message", "message": "should not appear automatically"}}),
        encoding="utf-8",
    )

    app = create_app(cfg)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project = (await client.post("/projects", json={"path": str(project_dir)})).json()
        chats = (await client.get(f"/projects/{project['id']}/chats")).json()
        assert chats == []


def test_delete_project_removes_local_chat_projection(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)

    project = projects.create_project(str(project_dir))
    chat = chats.create_chat(project["id"], "local")
    messages.insert_message(chat["id"], "user", "hello", kind="instruction")

    projects.delete_project(project["id"])

    assert db.fetchall("SELECT * FROM projects WHERE id = ?", (project["id"],)) == []
    assert db.fetchall("SELECT * FROM chats WHERE project_id = ?", (project["id"],)) == []
    assert db.fetchall("SELECT * FROM messages WHERE chat_id = ?", (chat["id"],)) == []
    db.close()


def test_input_history_returns_latest_user_instructions_without_loading_full_history(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)

    project = projects.create_project(str(project_dir))
    chat = chats.create_chat(project["id"], "history")
    for index in range(105):
        # The host clock need not move forward between inserts. Use fixed
        # timestamps, with two instructions sharing each timestamp to exercise
        # the insertion-order tie-breaker, including at the 100-item cutoff.
        created_at = f"2026-09-21T12:00:00.{index // 2:06d}Z"
        messages.insert_message(chat["id"], "user", f"instruction-{index:03d}", kind="instruction", created_at=created_at)
        messages.insert_message(chat["id"], "assistant", f"work-{index:03d}", kind="work", created_at=created_at)
    messages.insert_message(chat["id"], "assistant", "conclusion", kind="conclusion", created_at="2026-09-21T12:00:01Z")
    messages.insert_message(chat["id"], "user", "older instruction stored late", kind="instruction", created_at="2026-09-21T11:59:59Z")

    history = messages.list_input_history(project["id"], chat["id"], 100)

    assert history == [f"instruction-{index:03d}" for index in range(5, 105)]
    db.close()


@pytest.mark.asyncio
async def test_startup_does_not_index_registered_project_transcripts(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    sessions = cfg.codex_home / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "session.jsonl").write_text(
        json_line({"type": "session_meta", "payload": {"id": "thr_startup", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}}),
        encoding="utf-8",
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    project = projects.create_project(str(project_dir))
    db.close()

    app = create_app(cfg)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        chats = (await client.get(f"/projects/{project['id']}/chats")).json()
        assert chats == []


@pytest.mark.asyncio
async def test_project_chat_message_run_flow(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "README.md").write_text("# Hello\n", encoding="utf-8")

    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project_resp = await client.post("/projects", json={"path": str(project_dir), "name": "demo"})
        assert project_resp.status_code == 200
        project_id = project_resp.json()["id"]

        chat_resp = await client.post(f"/projects/{project_id}/chats", json={"title": "test"})
        assert chat_resp.status_code == 200
        chat_id = chat_resp.json()["id"]

        msg_resp = await client.post(
            f"/projects/{project_id}/chats/{chat_id}/messages",
            json={"content": "say hello"},
        )
        assert msg_resp.status_code == 200
        assert msg_resp.json()["messageId"].startswith("msg_")
        run_id = msg_resp.json()["runId"]

        for _ in range(100):
            run = (await client.get(f"/runs/{run_id}")).json()
            if run["status"] == "succeeded":
                break
            await asyncio.sleep(0.02)
        assert run["status"] == "succeeded"

        messages = (await client.get(f"/projects/{project_id}/chats/{chat_id}/messages")).json()
        assert [message["role"] for message in messages] == ["user", "assistant"]
        assert "Fake Codex run" in messages[1]["content"]


@pytest.mark.asyncio
async def test_archive_chat_hides_it_from_chat_list(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()

    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project_id = (await client.post("/projects", json={"path": str(project_dir)})).json()["id"]
        keep_id = (await client.post(f"/projects/{project_id}/chats", json={"title": "keep"})).json()["id"]
        archive_id = (await client.post(f"/projects/{project_id}/chats", json={"title": "archive"})).json()["id"]

        archive = await client.post(f"/projects/{project_id}/chats/{archive_id}/archive")
        assert archive.status_code == 200
        assert archive.json()["id"] == archive_id

        chats = (await client.get(f"/projects/{project_id}/chats")).json()
        assert [chat["id"] for chat in chats] == [keep_id]

        direct = await client.get(f"/projects/{project_id}/chats/{archive_id}")
        assert direct.status_code == 200


@pytest.mark.asyncio
async def test_permanent_chat_delete_blocks_concurrent_submission(linux_tmp_path: Path, monkeypatch) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    started, finish = asyncio.Event(), asyncio.Event()
    requests = []

    async def request(self, method, params=None, timeout=None):
        requests.append((method, params))
        assert method == "thread/delete"
        assert timeout == 120
        started.set()
        await finish.wait()
        return {}

    monkeypatch.setattr(AppServerClient, "request", request)
    base = make_test_config(linux_tmp_path)
    cfg = Config(**(base.__dict__ | {"runner_mode": "app-server"}))
    app = create_app(cfg)
    db = app.state.db
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    project_id = projects.create_project(str(project_dir))["id"]
    keep = chats.upsert_chat_index(project_id, "keep_thread", "Keep", "keep_thread", utc_now(), utc_now())
    chat = chats.upsert_chat_index(project_id, "delete_thread", "Delete", "delete_thread", utc_now(), utc_now())
    chat_id = chat["id"]
    automations = AutomationService(db, projects, chats)
    rule = automations.create_automation(project_id, chat_id, "Rule", "Prompt", 60, True)
    path = f"/projects/{project_id}/chats/{chat_id}"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            db.execute("INSERT INTO runs(id, chat_id, status) VALUES (?, ?, 'queued')", ("queued_run", chat_id))
            busy = await client.post(f"{path}/permanent-delete", json={})
            assert busy.status_code == 409 and not requests
            db.execute("DELETE FROM runs WHERE id='queued_run'")
            deletion = asyncio.create_task(client.post(f"{path}/permanent-delete", json={}))
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                blocked = await client.post(f"{path}/messages", json={"content": "new instruction"})
                assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "chat_deleting"
            finally:
                finish.set()
                response = await asyncio.wait_for(deletion, timeout=2)
            assert response.status_code == 200 and response.json() == {"deleted": True}
            assert requests == [("thread/delete", {"threadId": "delete_thread"})]
            assert [row["id"] for row in chats.list_chats(project_id)] == [keep["id"]]
            assert db.fetchone("SELECT 1 FROM automations WHERE id=?", (rule["id"],)) is None
    finally:
        db.close()


def test_insert_message_updates_chat_sort_time(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)

    project_id = projects.create_project(str(project_dir))["id"]
    older = chats.create_chat(project_id, "older")
    newer = chats.create_chat(project_id, "newer")
    db.execute("UPDATE chats SET updated_at = ? WHERE id = ?", ("2026-06-27T00:00:00Z", older["id"]))
    db.execute("UPDATE chats SET updated_at = ? WHERE id = ?", ("2026-06-27T00:00:01Z", newer["id"]))

    messages.insert_message(older["id"], "user", "bump older", kind="instruction")

    assert [chat["id"] for chat in chats.list_chats(project_id)] == [older["id"], newer["id"]]
    db.close()


@pytest.mark.asyncio
async def test_app_server_delete_chat_is_local_index_only(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = RecordingAppServer()
    service = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thr_delete", "delete me", "thr_delete", utc_now(), utc_now())["id"]

    await service.delete_chat(project_id, chat_id)

    assert app_server.requests == []
    assert chats.list_chats(project_id) == []
    db.close()


@pytest.mark.asyncio
async def test_app_server_archive_chat_archives_thread(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = RecordingAppServer()
    service = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thr_archive", "archive me", "thr_archive", utc_now(), utc_now())["id"]

    archived = await service.archive_chat(project_id, chat_id)

    assert archived["id"] == chat_id
    assert app_server.requests == [("thread/archive", {"threadId": "thr_archive"})]
    assert chats.list_chats(project_id) == []
    db.close()


@pytest.mark.asyncio
async def test_app_server_update_chat_uses_codex_session_id(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = RecordingAppServer()
    service = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chats.upsert_chat_index(project_id, "local_chat", "old title", "actual_thread", utc_now(), utc_now())

    updated = await service.update_chat(project_id, "local_chat", "local title")

    assert updated["title"] == "local title"
    assert app_server.requests == [("thread/name/set", {"threadId": "actual_thread", "name": "local title"})]
    assert chats.get_chat(project_id, "local_chat")["title"] == "local title"
    db.close()


@pytest.mark.asyncio
async def test_app_server_update_chat_keeps_local_title_when_app_server_fails(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = FailingNameAppServer()
    service = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chats.upsert_chat_index(project_id, "thr_rename", "old title", "thr_rename", utc_now(), utc_now())

    updated = await service.update_chat(project_id, "thr_rename", "local title")

    assert updated["title"] == "local title"
    assert app_server.requests == [("thread/name/set", {"threadId": "thr_rename", "name": "local title"})]
    assert chats.get_chat(project_id, "thr_rename")["title"] == "local title"
    db.close()


@pytest.mark.asyncio
async def test_app_server_usage_capacity_reads_rate_limits() -> None:
    app_server = UsageAppServer()
    service = AppServerUsageService(app_server)  # type: ignore[arg-type]

    capacity = await service.read_capacity()

    assert app_server.requests == [("account/rateLimits/read", {})]
    assert capacity["fiveHour"] == {
        "usedPercent": 40.0,
        "remainingPercent": 60.0,
        "windowMinutes": 300,
        "resetsAt": "2026-07-01T08:00:00Z",
    }
    assert capacity["weekly"] == {
        "usedPercent": 89.0,
        "remainingPercent": 11.0,
        "windowMinutes": 10080,
        "resetsAt": "2026-07-07T08:00:00Z",
    }
    assert capacity["planType"] == "prolite"
    assert capacity["resetCredits"] == {"availableCount": 1}
    assert capacity["codexCredits"] == {"hasCredits": False, "unlimited": False, "balance": "0"}


@pytest.mark.asyncio
async def test_usage_capacity_respects_client_provider_over_saved_model(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = replace(make_test_config(linux_tmp_path), runner_mode="app-server", model="opencode:gpt-6.2-sol")
    upstream = UsageAppServer()

    async def request(self, method, params=None):
        assert self.provider == "openai"
        return await upstream.request(method, params)

    monkeypatch.setattr(AppServerClient, "request", request)
    app = create_app(cfg)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            saved = (await client.get("/usage/capacity")).json()
            assert saved["provider"] == "opencode" and saved["weekly"] is None

            response = await client.get("/usage/capacity", params={"provider": "openai"})
            assert response.status_code == 200
            selected = response.json()
            assert selected["provider"] == "openai"
            assert selected["weekly"]["remainingPercent"] == 11
            assert upstream.requests == [("account/rateLimits/read", {})]

            assert (await client.get("/usage/capacity", params={"provider": "invalid"})).status_code == 422
            assert (await client.get("/settings")).json()["model"] == "opencode:gpt-6.2-sol"
    finally:
        app.state.db.close()


@pytest.mark.asyncio
async def test_app_server_usage_capacity_reads_deepseek_balance_without_app_server() -> None:
    async def fake_balance() -> dict:
        return {
            "status": "ok",
            "isAvailable": True,
            "balanceInfos": [
                {
                    "currency": "USD",
                    "totalBalance": "12.50",
                    "grantedBalance": "2.50",
                    "toppedUpBalance": "10.00",
                }
            ],
        }

    app_server = UsageAppServer()
    service = AppServerUsageService(app_server, fake_balance)  # type: ignore[arg-type]

    capacity = await service.read_capacity("deepseek")

    assert app_server.requests == []
    assert capacity["provider"] == "deepseek"
    assert capacity["fiveHour"] is None
    assert capacity["weekly"] is None
    assert capacity["deepseekBalance"]["balanceInfos"][0]["totalBalance"] == "12.50"


@pytest.mark.asyncio
async def test_app_server_archive_chat_falls_back_for_missing_thread(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = MissingArchiveAppServer()
    service = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "missing_thread", "archive me", "missing_thread", utc_now(), utc_now())["id"]

    archived = await service.archive_chat(project_id, chat_id)

    assert archived["id"] == chat_id
    assert app_server.requests == [("thread/archive", {"threadId": "missing_thread"})]
    assert chats.list_chats(project_id) == []
    db.close()


@pytest.mark.asyncio
async def test_app_server_archive_chat_hides_row_when_app_server_fails(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = FailingArchiveAppServer()
    service = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thr_archive", "archive me", "thr_archive", utc_now(), utc_now())["id"]

    archived = await service.archive_chat(project_id, chat_id)

    assert archived["id"] == chat_id
    assert app_server.requests == [("thread/archive", {"threadId": "thr_archive"})]
    assert chats.list_chats(project_id) == []
    db.close()


@pytest.mark.asyncio
async def test_app_server_messages_are_loaded_from_transcript_jsonl(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    sessions = cfg.codex_home / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "thread.jsonl").write_text(
        json_line({"timestamp": "2026-06-27T00:00:00Z", "type": "session_meta", "payload": {"id": "thr_messages", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}})
        + json_line({"timestamp": "2026-06-27T00:00:01Z", "type": "event_msg", "payload": {"type": "user_message", "message": "hello"}})
        + json_line({"timestamp": "2026-06-27T00:00:02Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "working"}], "phase": "commentary"}})
        + json_line({"timestamp": "2026-06-27T00:00:03Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}], "phase": "final_answer"}}),
        encoding="utf-8",
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = RecordingAppServer()
    service = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]

    project = projects.create_project(str(project_dir))
    chats.upsert_chat_index(project["id"], "thr_messages", "messages", "thr_messages", utc_now(), utc_now(), str(sessions / "thread.jsonl"))
    messages.insert_message("thr_messages", "assistant", "workingdone", kind="conclusion")

    loaded = await service.list_messages(project["id"], "thr_messages")

    assert app_server.requests == []
    assert [(message["role"], message["content"], message["kind"]) for message in loaded] == [
        ("user", "hello", "instruction"),
        ("assistant", "working", "work"),
        ("assistant", "done", "conclusion"),
    ]
    db.close()


@pytest.mark.asyncio
async def test_transcript_user_message_file_mentions_become_image_attachments(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    sessions = cfg.codex_home / "sessions"
    sessions.mkdir(parents=True)
    message = "\n".join(
        [
            "Files mentioned by the user:",
            "codex-clipboard-image.png:",
            "C:/Users/sgk/AppData/Local/Temp/codex-clipboard-image.png",
            "",
            "My request for Codex:",
            "画像を貼るとこうなっちゃうんだよ。",
            "Codex could not read the local image at `C:\\Users\\sgk\\AppData\\Local\\Temp\\codex-clipboard-image.png`: No such file or directory (os error 2)",
        ]
    )
    (sessions / "thread.jsonl").write_text(
        json_line({"timestamp": "2026-06-27T00:00:00Z", "type": "session_meta", "payload": {"id": "thr_image", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}})
        + json_line({"timestamp": "2026-06-27T00:00:01Z", "type": "event_msg", "payload": {"type": "user_message", "message": message}}),
        encoding="utf-8",
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    service = AppServerThreadService(projects, chats, messages, transcripts, RecordingAppServer(), make_runtime_settings())  # type: ignore[arg-type]

    project = projects.create_project(str(project_dir))
    chats.upsert_chat_index(project["id"], "thr_image", "image", "thr_image", utc_now(), utc_now(), str(sessions / "thread.jsonl"))

    loaded = await service.list_messages(project["id"], "thr_image")

    assert len(loaded) == 1
    assert loaded[0]["content"] == "画像を貼るとこうなっちゃうんだよ。"
    assert loaded[0]["attachments"] == [
        {
            "path": "/mnt/c/Users/sgk/AppData/Local/Temp/codex-clipboard-image.png",
            "name": "codex-clipboard-image.png",
            "kind": "image",
            "uri": "file:///C:/Users/sgk/AppData/Local/Temp/codex-clipboard-image.png",
        }
    ]
    db.close()


@pytest.mark.asyncio
async def test_app_server_messages_include_transcript_command_activity(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    sessions = cfg.codex_home / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "thread.jsonl").write_text(
        json_line({"timestamp": "2026-06-27T00:00:00Z", "type": "session_meta", "payload": {"id": "thr_commands", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}})
        + json_line({"timestamp": "2026-06-27T00:00:01Z", "type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "arguments": "{\"cmd\":\"git status --short\",\"workdir\":\"/repo\"}", "call_id": "call_1"}})
        + json_line({"timestamp": "2026-06-27T00:00:02Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "call_1", "output": "Chunk ID: abc\nOutput:\n M file.txt\n"}}),
        encoding="utf-8",
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    service = AppServerThreadService(projects, chats, messages, transcripts, RecordingAppServer(), make_runtime_settings())  # type: ignore[arg-type]

    project = projects.create_project(str(project_dir))
    chats.upsert_chat_index(project["id"], "thr_commands", "commands", "thr_commands", utc_now(), utc_now(), str(sessions / "thread.jsonl"))

    loaded = await service.list_messages(project["id"], "thr_commands")

    assert len(loaded) == 1
    assert loaded[0]["role"] == "status"
    assert loaded[0]["kind"] == "status"
    assert loaded[0]["content"] == "コマンドを実行しました: git status --short"
    assert "$ cd /repo" in loaded[0]["activityDetails"]
    assert " M file.txt" in loaded[0]["activityDetails"]
    db.close()


@pytest.mark.asyncio
async def test_app_server_messages_include_reasoning_summary_and_tool_arguments(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    sessions = cfg.codex_home / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "thread.jsonl").write_text(
        json_line({"timestamp": "2026-06-27T00:00:00Z", "type": "session_meta", "payload": {"id": "thr_details", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}})
        + json_line({"timestamp": "2026-06-27T00:00:01Z", "type": "response_item", "payload": {"type": "reasoning", "summary": [{"type": "summary_text", "text": "調査対象を絞り込みます。"}], "encrypted_content": "not-for-display"}})
        + json_line({"timestamp": "2026-06-27T00:00:02Z", "type": "response_item", "payload": {"type": "function_call", "name": "filesystem.read", "arguments": "{\"path\":\"README.md\"}", "call_id": "call_1"}})
        + json_line({"timestamp": "2026-06-27T00:00:03Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "call_1", "output": "read complete"}}),
        encoding="utf-8",
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    service = AppServerThreadService(projects, chats, messages, transcripts, RecordingAppServer(), make_runtime_settings())  # type: ignore[arg-type]

    project = projects.create_project(str(project_dir))
    chats.upsert_chat_index(project["id"], "thr_details", "details", "thr_details", utc_now(), utc_now(), str(sessions / "thread.jsonl"))

    loaded = await service.list_messages(project["id"], "thr_details")

    assert len(loaded) == 2
    assert loaded[0]["content"] == "推論の要約"
    assert loaded[0]["activityDetails"] == "調査対象を絞り込みます。"
    assert "not-for-display" not in loaded[0]["activityDetails"]
    assert '"path": "README.md"' in loaded[1]["activityDetails"]
    assert "read complete" in loaded[1]["activityDetails"]
    db.close()


@pytest.mark.asyncio
async def test_app_server_messages_include_custom_tool_calls(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    sessions = cfg.codex_home / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "thread.jsonl").write_text(
        json_line({"timestamp": "2026-06-27T00:00:00Z", "type": "session_meta", "payload": {"id": "thr_custom_tool", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}})
        + json_line({"timestamp": "2026-06-27T00:00:01Z", "type": "response_item", "payload": {"type": "custom_tool_call", "name": "apply_patch", "input": "*** Begin Patch\napi_key=do-not-display\n*** End Patch", "call_id": "call_1"}})
        + json_line({"timestamp": "2026-06-27T00:00:02Z", "type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "call_1", "output": "Done!"}}),
        encoding="utf-8",
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    service = AppServerThreadService(projects, chats, messages, transcripts, RecordingAppServer(), make_runtime_settings())  # type: ignore[arg-type]

    project = projects.create_project(str(project_dir))
    chats.upsert_chat_index(project["id"], "thr_custom_tool", "custom tool", "thr_custom_tool", utc_now(), utc_now(), str(sessions / "thread.jsonl"))

    loaded = await service.list_messages(project["id"], "thr_custom_tool")

    assert len(loaded) == 1
    assert loaded[0]["content"] == "ツールを実行しました: apply_patch"
    assert "*** Begin Patch" in loaded[0]["activityDetails"]
    assert "do-not-display" not in loaded[0]["activityDetails"]
    assert "api_key=<redacted>" in loaded[0]["activityDetails"]
    assert "Done!" in loaded[0]["activityDetails"]
    db.close()


@pytest.mark.asyncio
async def test_app_server_messages_restore_persisted_run_reasoning_and_command_activity(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    service = AppServerThreadService(projects, chats, messages, transcripts, RecordingAppServer(), make_runtime_settings())  # type: ignore[arg-type]

    project = projects.create_project(str(project_dir))
    chat = chats.create_chat(project["id"], "persisted activity")
    run_id = "run_persisted_activity"
    db.execute(
        "INSERT INTO runs(id, chat_id, status, started_at, finished_at) VALUES (?, ?, 'succeeded', ?, ?)",
        (run_id, chat["id"], "2026-06-27T00:00:00Z", "2026-06-27T00:00:10Z"),
    )

    event_rows = [
        (1, "item/reasoning/textDelta", "推論を"),
        (2, "item/reasoning/textDelta", "続けます。"),
    ]
    for sequence, method, delta in event_rows:
        db.execute(
            "INSERT INTO run_events(run_id, sequence, event, data_json, created_at) VALUES (?, ?, 'progress', ?, ?)",
            (
                run_id,
                sequence,
                json.dumps({"method": method, "summary": method, "details": json.dumps({"itemId": "reasoning_1", "delta": delta}, ensure_ascii=False)}, ensure_ascii=False),
                f"2026-06-27T00:00:0{sequence}Z",
            ),
        )
    command_item = {
        "id": "command_1",
        "type": "commandExecution",
        "command": "git status --short",
        "cwd": "/repo",
        "status": "inProgress",
        "aggregatedOutput": None,
        "exitCode": None,
    }
    db.execute(
        "INSERT INTO run_events(run_id, sequence, event, data_json, created_at) VALUES (?, 3, 'progress', ?, '2026-06-27T00:00:03Z')",
        (run_id, json.dumps({"method": "item/started", "summary": "commandExecution", "details": json.dumps({"item": command_item}, ensure_ascii=False)}, ensure_ascii=False)),
    )
    db.execute(
        "INSERT INTO run_events(run_id, sequence, event, data_json, created_at) VALUES (?, 4, 'progress', ?, '2026-06-27T00:00:04Z')",
        (run_id, json.dumps({"method": "item/commandExecution/outputDelta", "summary": "commandExecution", "details": json.dumps({"itemId": "command_1", "delta": " M file.txt\n"}, ensure_ascii=False)}, ensure_ascii=False)),
    )
    completed_item = command_item | {"status": "completed", "aggregatedOutput": " M file.txt\n", "exitCode": 0}
    db.execute(
        "INSERT INTO run_events(run_id, sequence, event, data_json, created_at) VALUES (?, 5, 'progress', ?, '2026-06-27T00:00:05Z')",
        (run_id, json.dumps({"method": "item/completed", "summary": "commandExecution", "details": json.dumps({"item": completed_item}, ensure_ascii=False)}, ensure_ascii=False)),
    )

    loaded = await service.list_messages(project["id"], chat["id"])
    statuses = [message for message in loaded if message["role"] == "status"]

    assert len(statuses) == 2
    assert statuses[0]["content"] == "推論"
    assert statuses[0]["activityDetails"] == "推論を続けます。"
    assert statuses[0]["activityKind"] == "reasoning"
    assert statuses[0]["id"] == f"run-activity-{run_id}-1"
    assert statuses[1]["content"] == "コマンドを実行しました: git status --short"
    assert statuses[1]["activityKind"] == "work"
    assert "$ cd /repo" in statuses[1]["activityDetails"]
    assert "$ git status --short" in statuses[1]["activityDetails"]
    assert "exit: 0" in statuses[1]["activityDetails"]
    assert statuses[1]["activityDetails"].count(" M file.txt") == 1
    db.close()


@pytest.mark.asyncio
async def test_app_server_messages_use_saved_transcript_path_after_project_relocation_without_scanning(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    sessions = cfg.codex_home / "sessions"
    sessions.mkdir(parents=True)
    transcript_path = sessions / "thread.jsonl"
    transcript_path.write_text(
        json_line({"timestamp": "2026-06-27T00:00:00Z", "type": "session_meta", "payload": {"id": "thr_saved", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}})
        + json_line({"timestamp": "2026-06-27T00:00:01Z", "type": "event_msg", "payload": {"type": "user_message", "message": "hello from saved path"}}),
        encoding="utf-8",
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = RecordingAppServer()
    service = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]

    project = projects.create_project(str(project_dir))
    chats.upsert_chat_index(project["id"], "thr_saved", "saved", "thr_saved", utc_now(), utc_now(), str(transcript_path))
    destination_parent = linux_tmp_path / "moved"
    destination_parent.mkdir()
    projects.relocate_project(project["id"], str(destination_parent), "renamed-project")
    monkeypatch.setattr(transcripts, "_transcript_sessions", lambda: (_ for _ in ()).throw(AssertionError("unexpected transcript scan")))

    loaded = await service.list_messages(project["id"], "thr_saved")

    assert [(message["role"], message["content"]) for message in loaded] == [("user", "hello from saved path")]
    db.close()


@pytest.mark.asyncio
async def test_app_server_messages_backfills_missing_transcript_path(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    sessions = cfg.codex_home / "sessions"
    sessions.mkdir(parents=True)
    transcript_path = sessions / "thread.jsonl"
    transcript_path.write_text(
        json_line({"timestamp": "2026-06-27T00:00:00Z", "type": "session_meta", "payload": {"id": "thr_backfill", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}})
        + json_line({"timestamp": "2026-06-27T00:00:01Z", "type": "event_msg", "payload": {"type": "user_message", "message": "hello from backfill"}}),
        encoding="utf-8",
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = RecordingAppServer()
    service = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]

    project = projects.create_project(str(project_dir))
    chats.upsert_chat_index(project["id"], "thr_backfill", "backfill", "thr_backfill", utc_now(), utc_now())

    loaded = await service.list_messages(project["id"], "thr_backfill")

    row = chats.get_chat_row(project["id"], "thr_backfill")
    assert [(message["role"], message["content"]) for message in loaded] == [("user", "hello from backfill")]
    assert row["transcript_path"] == str(transcript_path.resolve())
    db.close()


@pytest.mark.asyncio
async def test_transcript_index_reuses_existing_chat_by_codex_session_id(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    sessions = cfg.codex_home / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "session.jsonl").write_text(
        json_line({"timestamp": "2026-06-27T00:00:00Z", "type": "session_meta", "payload": {"id": "session_1", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}}),
        encoding="utf-8",
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats)

    project = projects.create_project(str(project_dir))
    chats.upsert_chat_index(project["id"], "thread_1", "existing", "session_1", utc_now(), utc_now())

    transcripts.index_project(project)

    rows = db.fetchall("SELECT id, codex_session_id FROM chats WHERE project_id = ?", (project["id"],))
    assert rows == [{"id": "thread_1", "codex_session_id": "session_1"}]
    db.close()


def test_chat_index_preserves_newer_local_title(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    project_id = projects.create_project(str(project_dir))["id"]

    chats.upsert_chat_index(project_id, "thread_1", "DB title", "thread_1", "2026-06-30T00:00:00Z", "2026-06-30T00:00:00Z")
    chats.update_chat(project_id, "thread_1", "Local renamed title")
    chats.upsert_chat_index(project_id, "thread_1", "Old DB title", "thread_1", "2026-06-30T00:00:00Z", "2026-06-30T00:00:00Z")

    row = chats.get_chat(project_id, "thread_1")
    assert row["title"] == "Local renamed title"
    db.close()


def test_chat_index_preserves_local_title_override_against_newer_sync(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    project_id = projects.create_project(str(project_dir))["id"]

    chats.upsert_chat_index(project_id, "thread_1", "DB title", "thread_1", "2026-06-30T00:00:00Z", "2026-06-30T00:00:00Z")
    chats.update_chat(project_id, "thread_1", "Local renamed title")
    chats.upsert_chat_index(project_id, "thread_1", "Newer DB title", "thread_1", "2026-06-30T00:00:00Z", "2026-07-01T00:00:00Z")

    row = chats.get_chat(project_id, "thread_1")
    assert row["title"] == "Local renamed title"
    db.close()


def test_chat_index_preserves_automatic_title_against_newer_sync(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    project_id = projects.create_project(str(project_dir))["id"]

    chats.upsert_chat_index(project_id, "thread_1", "最初の指示全文", "thread_1", "2026-06-30T00:00:00Z", "2026-06-30T00:00:00Z")
    assert chats.set_automatic_title(project_id, "thread_1", "簡潔な自動タイトル") is True
    chats.upsert_chat_index(project_id, "thread_1", "最初の指示全文", "thread_1", "2026-06-30T00:00:00Z", "2026-07-01T00:00:00Z")

    row = chats.get_chat(project_id, "thread_1")
    assert row["title"] == "簡潔な自動タイトル"
    db.close()


def test_chat_index_does_not_replace_concrete_title_with_new_chat(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    project_id = projects.create_project(str(project_dir))["id"]

    chats.upsert_chat_index(project_id, "thread_1", "最初の指示文", "thread_1", "2026-06-30T00:00:00Z", "2026-06-30T00:00:00Z")
    chats.upsert_chat_index(project_id, "thread_1", "New Chat", "thread_1", "2026-06-30T00:00:00Z", "2026-07-01T00:00:00Z")

    row = chats.get_chat(project_id, "thread_1")
    assert row["title"] == "最初の指示文"
    db.close()


def test_chat_index_keeps_local_title_override_when_sync_matches(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    project_id = projects.create_project(str(project_dir))["id"]

    chats.upsert_chat_index(project_id, "thread_1", "DB title", "thread_1", "2026-06-30T00:00:00Z", "2026-06-30T00:00:00Z")
    chats.update_chat(project_id, "thread_1", "Local renamed title")
    chats.upsert_chat_index(project_id, "thread_1", "Local renamed title", "thread_1", "2026-06-30T00:00:00Z", "2026-07-01T00:00:00Z")
    chats.upsert_chat_index(project_id, "thread_1", "Newer DB title", "thread_1", "2026-06-30T00:00:00Z", "2026-07-02T00:00:00Z")

    row = chats.get_chat(project_id, "thread_1")
    assert row["title"] == "Local renamed title"
    db.close()


def test_chat_index_compares_fractional_timestamps(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    project_id = projects.create_project(str(project_dir))["id"]

    chats.upsert_chat_index(project_id, "thread_1", "Local title", "thread_1", "2026-06-30T00:00:00Z", "2026-06-30T00:00:00.500Z")
    chats.upsert_chat_index(project_id, "thread_1", "Older DB title", "thread_1", "2026-06-30T00:00:00Z", "2026-06-30T00:00:00Z")

    row = chats.get_chat(project_id, "thread_1")
    assert row["title"] == "Local title"
    assert row["updatedAt"] == "2026-06-30T00:00:00.500Z"
    db.close()


def test_chat_index_accepts_newer_codex_title(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    project_id = projects.create_project(str(project_dir))["id"]

    chats.upsert_chat_index(project_id, "thread_1", "Local title", "thread_1", "2026-06-30T00:00:00Z", "2026-06-30T00:00:00Z")
    chats.upsert_chat_index(project_id, "thread_1", "New DB title", "thread_1", "2026-06-30T00:00:00Z", "2026-07-01T00:00:00Z")

    row = chats.get_chat(project_id, "thread_1")
    assert row["title"] == "New DB title"
    assert row["updatedAt"] == "2026-07-01T00:00:00Z"
    db.close()


@pytest.mark.asyncio
async def test_list_chats_dedupes_existing_duplicate_codex_session_id(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    project_id = projects.create_project(str(project_dir))["id"]
    now = utc_now()
    db.execute(
        "INSERT INTO chats(id, project_id, title, codex_session_id, created_at, updated_at, archived_at) VALUES (?, ?, ?, ?, ?, ?, NULL)",
        ("old_index_id", project_id, "duplicate old", "session_1", now, "2026-06-27T00:00:00Z"),
    )
    db.execute(
        "INSERT INTO chats(id, project_id, title, codex_session_id, created_at, updated_at, archived_at) VALUES (?, ?, ?, ?, ?, ?, NULL)",
        ("session_1", project_id, "duplicate exact", "session_1", now, "2026-06-27T00:00:01Z"),
    )

    indexed_chats = chats.list_chats(project_id)

    assert [(chat["id"], chat["title"]) for chat in indexed_chats] == [("session_1", "duplicate exact")]
    db.close()


@pytest.mark.asyncio
async def test_app_server_run_uses_chat_id_before_codex_session_id(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = TurnStartAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "session_1", utc_now(), utc_now())["id"]

    result = await runs.start_message_run(project_id, chat_id, "hello")

    assert result["messageId"].startswith("msg_")
    assert app_server.requests == [
        ("thread/settings/update", {"threadId": "thread_1", "approvalPolicy": "never", "approvalsReviewer": "user", "permissions": ":danger-full-access"}),
        ("turn/start", {"threadId": "thread_1", "cwd": str(project_dir), "input": [{"type": "text", "text": "hello"}]}),
    ]
    db.close()


@pytest.mark.asyncio
async def test_app_server_run_allows_parallel_different_chats(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = TurnStartAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=2, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_1 = chats.upsert_chat_index(project_id, "thread_1", "one", "thread_1", utc_now(), utc_now())["id"]
    chat_2 = chats.upsert_chat_index(project_id, "thread_2", "two", "thread_2", utc_now(), utc_now())["id"]

    first = await runs.start_message_run(project_id, chat_1, "hello 1")
    second = await runs.start_message_run(project_id, chat_2, "hello 2")

    assert first["runId"] != second["runId"]
    active = runs.list_run_diagnostics()
    assert sorted(run["chatId"] for run in active) == [chat_1, chat_2]
    assert {run["projectId"] for run in runs.list_active_runs()} == {project_id}
    db.close()


@pytest.mark.asyncio
async def test_app_server_serializes_turn_start_handshake_per_provider(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)

    class BlockingFirstTurnStart(TurnStartAppServer):
        def __init__(self) -> None:
            super().__init__()
            self.first_turn_start_entered = asyncio.Event()
            self.allow_first_turn_start = asyncio.Event()
            self.turn_start_count = 0

        async def request(self, method: str, params: dict) -> dict:
            self.requests.append((method, params))
            if method != "turn/start":
                return {}
            self.turn_start_count += 1
            if self.turn_start_count == 1:
                self.first_turn_start_entered.set()
                await self.allow_first_turn_start.wait()
            return {"turn": {"id": f"turn_{self.turn_start_count}"}}

    app_server = BlockingFirstTurnStart()
    threads = AppServerThreadService(projects, chats, messages, TranscriptImportService(cfg, projects, chats), app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=2, settings=make_runtime_settings())  # type: ignore[arg-type]
    project_id = projects.create_project(str(project_dir))["id"]
    chat_1 = chats.upsert_chat_index(project_id, "thread_1", "one", "thread_1", utc_now(), utc_now())["id"]
    chat_2 = chats.upsert_chat_index(project_id, "thread_2", "two", "thread_2", utc_now(), utc_now())["id"]

    first_task = asyncio.create_task(runs.start_message_run(project_id, chat_1, "hello 1"))
    await asyncio.wait_for(app_server.first_turn_start_entered.wait(), timeout=1)
    second_task = asyncio.create_task(runs.start_message_run(project_id, chat_2, "hello 2"))
    await asyncio.sleep(0)

    assert [method for method, _ in app_server.requests] == ["thread/settings/update", "turn/start"]
    assert not second_task.done()

    app_server.allow_first_turn_start.set()
    first, second = await asyncio.gather(first_task, second_task)
    assert first["runId"] != second["runId"]
    assert [method for method, _ in app_server.requests] == [
        "thread/settings/update",
        "turn/start",
        "thread/settings/update",
        "turn/start",
    ]
    assert len(runs.list_active_runs()) == 2
    db.close()


@pytest.mark.asyncio
async def test_app_server_run_rejects_parallel_same_chat(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = TurnStartAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=2, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "one", "thread_1", utc_now(), utc_now())["id"]

    await runs.start_message_run(project_id, chat_id, "hello 1")
    with pytest.raises(AppError) as exc:
        await runs.start_message_run(project_id, chat_id, "hello 2")

    assert exc.value.code == "run_already_active_in_chat"
    db.close()


@pytest.mark.asyncio
async def test_app_server_run_uses_runtime_settings(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = TurnStartAppServer()
    settings = make_runtime_settings(":workspace", "on-request", "gpt-5-codex")
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, settings)  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=settings)  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]

    await runs.start_message_run(project_id, chat_id, "hello")

    assert app_server.requests[0] == ("thread/settings/update", {"threadId": "thread_1", "approvalPolicy": "on-request", "approvalsReviewer": "user", "permissions": ":workspace", "model": "gpt-5-codex"})
    db.close()


@pytest.mark.asyncio
async def test_app_server_run_uses_chat_specific_runtime_settings(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = TurnStartAppServer()
    defaults = make_runtime_settings(":workspace", "on-request", "gpt-5-codex")
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, defaults)  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=defaults)  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    chats.update_chat_settings(
        project_id,
        chat_id,
        {
            "permission_profile": ":read-only",
            "approval_policy": "never",
            "approvals_reviewer": "user",
            "model": "deepseek-v4-flash",
            "reasoning_effort": "max",
        },
    )

    await runs.start_message_run(project_id, chat_id, "hello")

    assert chats.list_model_reasoning_history()[0] == {
        "model": "deepseek-v4-flash",
        "reasoning_effort": "max",
    }

    assert app_server.requests[0] == (
        "thread/settings/update",
        {
            "threadId": "thread_1",
            "approvalPolicy": "never",
            "approvalsReviewer": "user",
            "permissions": ":read-only",
            "model": "deepseek-v4-flash",
            "effort": "max",
        },
    )
    db.close()


@pytest.mark.asyncio
async def test_app_server_run_uses_runtime_model_and_approval_policy(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = TurnStartAppServer()
    settings = make_runtime_settings(":workspace", "on-request", "gpt-5-codex", "high", "auto_review")
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, settings)  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=settings)  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]

    await runs.start_message_run(project_id, chat_id, "hello")

    assert app_server.requests[0] == (
        "thread/settings/update",
        {"threadId": "thread_1", "approvalPolicy": "on-request", "approvalsReviewer": "auto_review", "permissions": ":workspace", "model": "gpt-5-codex", "effort": "high"},
    )
    db.close()


@pytest.mark.asyncio
async def test_app_server_run_routes_each_run_to_selected_provider(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    openai = TurnStartAppServer()
    deepseek = TurnStartAppServer()

    class ProviderPool:
        def client_for_provider(self, provider: str):
            return deepseek if provider == "deepseek" else openai

    settings = make_runtime_settings(model="deepseek-v4-flash")
    threads = AppServerThreadService(projects, chats, messages, transcripts, ProviderPool(), settings)  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, ProviderPool(), max_concurrent_runs=2, settings=settings)  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    deepseek_chat = chats.upsert_chat_index(project_id, "deepseek_thread", "deepseek", "deepseek_thread", utc_now(), utc_now())["id"]
    openai_chat = chats.upsert_chat_index(project_id, "openai_thread", "openai", "openai_thread", utc_now(), utc_now())["id"]

    deepseek_result = await runs.start_message_run(project_id, deepseek_chat, "use deepseek")
    settings.model = "gpt-5-codex"
    openai_result = await runs.start_message_run(project_id, openai_chat, "use openai")

    assert deepseek.requests[0][0] == "thread/settings/update"
    assert openai.requests[0][0] == "thread/settings/update"
    assert runs.get_run(deepseek_result["runId"])["provider"] == "deepseek"
    assert runs.get_run(openai_result["runId"])["provider"] == "openai"
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("create_locally", [False, True])
@pytest.mark.parametrize("native_provider", ["windows-openai", "windows-openai-api"])
async def test_windows_runtime_roundtrip_reuses_each_thread_in_one_chat(linux_tmp_path: Path, create_locally: bool, native_provider: str) -> None:
    folder = linux_tmp_path / "project"
    folder.mkdir()
    cfg = replace(make_test_config(linux_tmp_path), wsl_distro_name="TestDistro")
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)

    class Server(TurnStartAppServer):
        def __init__(self, thread_id):
            super().__init__()
            self.thread_id = thread_id

        def validate_native_launch(self):
            return "/mnt/c/codex.exe", {}

        async def request(self, method, params, **kwargs):
            if method == "model/list":
                return {"data": [
                    {"id": "native-default", "isDefault": True, "defaultReasoningEffort": "medium"},
                    {"id": "native-other", "isDefault": False, "defaultReasoningEffort": "high"},
                ]}
            if method == "thread/start":
                self.requests.append((method, params))
                return {"thread": {"id": self.thread_id}}
            return await super().request(method, params)

    wsl, native = Server("wsl-thread"), Server("windows-thread")
    pool = SimpleNamespace(client_for_provider=lambda provider: {"openai": wsl, native_provider: native}[provider])
    settings = make_runtime_settings()
    threads = AppServerThreadService(projects, chats, messages, transcripts, pool, settings)
    runs = AppServerRunService(projects, threads, messages, pool, 1, settings, db=db)
    project = projects.create_project(str(folder))["id"]
    chat = (chats.create_chat(project, "Exercise") if create_locally else await threads.create_chat(project, "Exercise"))["id"]
    file = folder / "fixture note.txt"
    file.write_text("test", encoding="utf-8")
    picture = folder / "fixture.png"
    picture.touch()
    attachments = [{"path": str(file), "kind": "file"}, {"path": str(picture), "kind": "image"}]

    async def turn(server, model, prompt, reply, effort=None, attach=False):
        result = await runs.submit_message(project, chat, prompt, attachments if attach else None, requested_model=model, requested_effort=effort)
        run_id = result["runId"]
        async with asyncio.timeout(3):
            while runs.get_run(run_id)["status"] == "queued":
                await asyncio.sleep(0.01)
            assert runs.get_run(run_id)["status"] == "running"
            if server is native:
                with pytest.raises(AppError) as blocked:
                    await runs.submit_followup(run_id, "Do not change the environment", requested_model="")
                assert blocked.value.code == "run_already_active_in_chat"
                with pytest.raises(AppError) as remote_blocked:
                    await runs.submit_followup(run_id, "Do not steer from Web", require_explicit_api=True)
                assert remote_blocked.value.code == "windows_runtime_unsupported"
                if attach:
                    await runs.submit_followup(run_id, "Check these attachments too", attachments, requested_model=model)
            common = {"threadId": server.thread_id, "turnId": "turn_1"}
            server.subscribers[-1].put_nowait(AppServerNotification("item/completed", common | {
                "item": {"id": run_id, "type": "agentMessage", "phase": "final_answer", "text": reply},
            }))
            server.subscribers[-1].put_nowait(AppServerNotification("turn/completed", {"threadId": server.thread_id,
                "turn": {"id": "turn_1", "status": "completed"}}))
            while runs.get_run(run_id)["status"] == "running":
                await asyncio.sleep(0.01)
            assert runs.get_run(run_id)["status"] == "succeeded"

    try:
        if create_locally:
            assert not wsl.requests
        await turn(native, native_provider + ":native-other", "Windows one", "Native answer", "xhigh", attach=True)
        await turn(wsl, "", "WSL two", "Linux answer")
        await turn(native, native_provider + ":", "Windows three", "Native again", "")
        assert sum(method == "thread/start" for method, _ in native.requests) == 1
        assert sum(method == "thread/start" for method, _ in wsl.requests) == 1
        native_turns = [params for method, params in native.requests if method == "turn/start"]
        assert {params["threadId"] for params in native_turns} == {"windows-thread"}
        steered = [params for method, params in native.requests if method == "turn/steer"]
        expected_file = "\\\\wsl.localhost\\TestDistro" + str(file).replace("/", "\\")
        expected_image = "\\\\wsl.localhost\\TestDistro" + str(picture).replace("/", "\\")
        for submitted in (native_turns[0], steered[0]):
            assert expected_file in submitted["input"][0]["text"]
            assert submitted["input"][1:] == [
                {"type": "mention", "name": file.name, "path": expected_file},
                {"type": "localImage", "path": expected_image},
            ]
        context = native_turns[-1]["input"][0]["text"]
        assert "WSL two" in context and "Linux answer" in context and "Windows one" not in context
        native_settings = [params for method, params in native.requests if method == "thread/settings/update"]
        assert (native_settings[0]["model"], native_settings[0]["effort"]) == ("native-other", "xhigh")
        assert (native_settings[-1]["model"], native_settings[-1]["effort"]) == ("native-default", "medium")
        visible = await threads.list_messages(project, chat)
        assert "Native again" in [row["content"] for row in visible]
    finally:
        await runs.close_submissions()
        await runs.close_watchers()
        db.close()


@pytest.mark.asyncio
async def test_openai_reuses_primary_thread_after_deepseek_was_mapped(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    transcript = cfg.codex_home / "sessions" / "primary.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("", encoding="utf-8")
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = TurnStartAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings(model="gpt-5-codex"))  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(
        project_id,
        "primary_thread",
        "existing",
        "primary_thread",
        utc_now(),
        utc_now(),
        str(transcript),
    )["id"]
    chats.upsert_provider_thread(project_id, chat_id, "deepseek", "deepseek_thread", history_initialized=True)

    provider_thread = await threads.ensure_provider_thread(
        project_id,
        chat_id,
        str(project_dir),
        make_runtime_settings(model="gpt-5-codex"),
    )

    assert provider_thread["thread_id"] == "primary_thread"
    assert app_server.requests == []
    db.close()


@pytest.mark.asyncio
async def test_provider_context_only_includes_messages_added_since_target_provider_was_active(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    threads = AppServerThreadService(projects, chats, messages, transcripts, TurnStartAppServer(), make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    old_user = messages.insert_message(chat_id, "user", "already known", kind="instruction")
    old_assistant = messages.insert_message(chat_id, "assistant", "known answer", kind="conclusion")
    new_user = messages.insert_message(chat_id, "user", "deepseek question", kind="instruction")
    new_assistant = messages.insert_message(chat_id, "assistant", "deepseek answer", kind="conclusion")
    synthetic = messages.insert_message(
        chat_id,
        "user",
        "以下はCodex Liteの同じチャットで、別のモデル提供元が応答した過去の表示内容です。nested",
        kind="instruction",
    )
    chats.upsert_provider_thread(project_id, chat_id, "openai", "thread_1", history_initialized=True)
    db.execute("UPDATE messages SET created_at = ? WHERE id IN (?, ?)", ("2026-08-03T00:00:01Z", old_user["id"], old_assistant["id"]))
    db.execute("UPDATE chat_provider_threads SET updated_at = ? WHERE chat_id = ? AND provider = ?", ("2026-08-03T00:00:02Z", chat_id, "openai"))
    db.execute("UPDATE messages SET created_at = ? WHERE id IN (?, ?, ?)", ("2026-08-03T00:00:03Z", new_user["id"], new_assistant["id"], synthetic["id"]))

    context = await threads.context_for_provider(project_id, chat_id, "openai")

    assert context == "User: deepseek question\n\nAssistant: deepseek answer"
    db.close()


@pytest.mark.asyncio
async def test_first_provider_context_excludes_work_messages_and_nested_context_prompts(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    threads = AppServerThreadService(projects, chats, messages, transcripts, TurnStartAppServer(), make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    messages.insert_message(chat_id, "user", "question", run_id="run_1", kind="instruction")
    messages.insert_message(chat_id, "assistant", "working details", run_id="run_1", kind="work")
    messages.insert_message(chat_id, "assistant", "final answer", run_id="run_1", kind="conclusion")
    messages.insert_message(
        chat_id,
        "user",
        "以下はCodex Liteの同じチャットで、別のモデル提供元が応答した過去の表示内容です。nested",
        kind="instruction",
    )

    context = await threads.context_for_provider(project_id, chat_id, "deepseek")

    assert context == "User: question\n\nAssistant: final answer"
    accepted = messages.insert_message(chat_id, "user", "new request\n\n添付: picture.png", kind="instruction")
    context = await threads.context_for_provider(project_id, chat_id, "deepseek",
                                                 exclude_content="new request", exclude_message_id=accepted["id"])
    assert context == "User: question\n\nAssistant: final answer"
    db.close()


@pytest.mark.asyncio
async def test_app_server_run_resumes_not_loaded_thread_before_turn(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = NotLoadedThreadAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]

    await runs.start_message_run(project_id, chat_id, "hello")

    assert app_server.requests == [
        ("thread/settings/update", {"threadId": "thread_1", "approvalPolicy": "never", "approvalsReviewer": "user", "permissions": ":danger-full-access"}),
        ("thread/read", {"threadId": "thread_1"}),
        ("thread/resume", {"threadId": "thread_1", "excludeTurns": True}),
        ("thread/settings/update", {"threadId": "thread_1", "approvalPolicy": "never", "approvalsReviewer": "user", "permissions": ":danger-full-access"}),
        ("turn/start", {"threadId": "thread_1", "cwd": str(project_dir), "input": [{"type": "text", "text": "hello"}]}),
    ]
    db.close()


@pytest.mark.asyncio
async def test_app_server_cancel_treats_already_finished_turn_as_cancelled(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = InterruptAlreadyFinishedAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    result = await runs.start_message_run(project_id, chat_id, "hello")

    cancelled = await runs.cancel_run(result["runId"])

    assert cancelled["status"] == "cancelled"
    assert app_server.requests[-1] == ("turn/interrupt", {"threadId": "thread_1", "turnId": "turn_1"})
    db.close()


@pytest.mark.asyncio
async def test_app_server_cancel_waits_until_thread_is_idle(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = InterruptThenIdleAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    result = await runs.start_message_run(project_id, chat_id, "hello")

    cancelled = await runs.cancel_run(result["runId"])

    assert cancelled["status"] == "cancelled"
    assert app_server.thread_read_count == 2
    db.close()


@pytest.mark.asyncio
async def test_app_server_run_can_be_steered(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    image_path = linux_tmp_path / "image.png"
    image_path.write_bytes(b"png")
    note_path = linux_tmp_path / "note.txt"
    note_path.write_text("hello", encoding="utf-8")
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = TurnStartAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    result = await runs.start_message_run(project_id, chat_id, "hello")

    steered = await runs.steer_run(
        result["runId"],
        "please continue with more detail",
        [
            {"path": str(image_path), "name": "image.png", "kind": "image"},
            {"path": str(note_path), "name": "note.txt", "kind": "file"},
        ],
    )

    assert steered["status"] == "running"
    assert steered["messageId"].startswith("msg_")
    assert app_server.requests[-1] == (
        "turn/steer",
        {
            "threadId": "thread_1",
            "expectedTurnId": "turn_1",
            "input": [
                {
                    "type": "text",
                    "text": (
                        "please continue with more detail\n\n"
                        "添付ファイルは次の絶対パスにあります。記載されたファイルを直接確認し、"
                        "同名ファイルをプロジェクト内や他の場所から探さないでください。\n"
                        f"- {note_path.resolve()}"
                    ),
                },
                {"type": "localImage", "path": str(image_path.resolve())},
                {"type": "mention", "name": "note.txt", "path": str(note_path.resolve())},
            ],
        },
    )
    stored_messages = messages.list_messages(project_id, chat_id)
    assert stored_messages[-1]["id"] == steered["messageId"]
    assert stored_messages[-1]["content"] == f"please continue with more detail\n\nAttachments:\n- image.png: {image_path}\n- note.txt: {note_path}"
    assert stored_messages[-1]["attachments"] == [
        {"path": str(image_path), "name": "image.png", "kind": "image"},
        {"path": str(note_path), "name": "note.txt", "kind": "file"},
    ]
    assert messages.list_run_instructions(result["runId"])[-1]["attachments"] == stored_messages[-1]["attachments"]
    db.close()


@pytest.mark.asyncio
async def test_submission_persists_attachment_metadata_without_cloud_image(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    image_path = project_dir / "photo.png"
    image_path.write_bytes(b"local image")
    app = create_app(make_test_config(linux_tmp_path))
    gateway = app.state.remote_gateway
    project = gateway.projects.create_project(str(project_dir))
    chat = gateway.chats.create_chat(project["id"], "test")
    started = asyncio.Event()
    release = asyncio.Event()

    async def delayed_start(*args):
        started.set()
        await release.wait()

    monkeypatch.setattr(gateway.app_runs, "_start_message_run_reserved", delayed_start)
    metadata = [{"path": str(image_path), "name": "photo.png", "kind": "image"}]
    try:
        accepted = await gateway.app_runs.submit_message(project["id"], chat["id"], "見て", metadata, "attachment-request")
        await started.wait()
        stored = gateway.app_runs.messages.list_run_instructions(accepted["runId"])
        assert len(stored) == 1 and stored[0]["attachments"] == metadata
        assert stored[0]["requestId"] == "attachment-request"
        page = await gateway.app_threads.list_message_page(project["id"], chat["id"], 10, None, None)
        assert next(message for message in page["messages"] if message["id"] == accepted["messageId"])["attachments"] == metadata
        remote = _remote_history(stored, str(project_dir))
        assert len(remote) == 1 and "attachments" not in remote[0]
        assert "local image" not in json.dumps(remote)
    finally:
        release.set()
        await gateway.app_runs.close_submissions()
        await gateway.app_runs.flush_events()
        app.state.db.close()


@pytest.mark.asyncio
async def test_app_server_run_keeps_active_turn_id_after_steer(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = SteerReturnsTurnAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings(), db=db)  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    result = await runs.start_message_run(project_id, chat_id, "hello")
    first, duplicate = await asyncio.gather(
        runs.steer_run(result["runId"], "please continue", request_id="steer-1"),
        runs.steer_run(result["runId"], "please continue", request_id="steer-1"),
    )
    assert first["messageId"] == duplicate["messageId"]
    assert len([entry for entry in app_server.requests if entry[0] == "turn/steer"]) == 1
    receipt = messages.get_submission_receipt(project_id, chat_id, "steer-1")
    assert receipt["messageId"] == first["messageId"]
    assert receipt["runId"] == result["runId"]
    with pytest.raises(AppError) as conflict:
        await runs.steer_run(result["runId"], "different", request_id="steer-1")
    assert conflict.value.code == "request_id_conflict"
    await runs.steer_run(result["runId"], "and keep going")
    assert app_server.requests[-1] == (
        "turn/steer",
        {
            "threadId": "thread_1",
            "expectedTurnId": "turn_1",
            "input": [{"type": "text", "text": "and keep going"}],
        },
    )
    await app_server.subscribers[-1].put(AppServerNotification("item/agentMessage/delta", {"threadId": "thread_1", "turnId": "turn_1", "delta": "continued"}))

    events = []
    async for event in runs.stream_events(result["runId"]):
        events.append(event)
        if "continued" in event:
            break

    assert any("continued" in event for event in events)
    snapshot = json.loads(events[0].split("data: ", 1)[1])
    assert [message["content"] for message in snapshot["messages"]] == ["hello", "please continue", "and keep going"]
    assert len([event for event in events if "event: instructions" in event]) == 3
    assert runs.get_run(result["runId"])["turnId"] == "turn_1"
    db.close()


@pytest.mark.asyncio
async def test_app_server_exit_finishes_stream_with_error(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = TurnStartAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    result = await runs.start_message_run(project_id, chat_id, "hello")
    await app_server.subscribers[-1].put(AppServerNotification("app_server/exited", {"message": "Codex app-server exited."}))

    events = []
    async for event in runs.stream_events(result["runId"]):
        events.append(event)
        if "event: error" in event:
            break

    assert any('"code": "app_server_closed"' in event for event in events)
    assert runs.get_run(result["runId"])["status"] == "failed"
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "cancel", "exhaust"])
async def test_overloaded_turn_retries_after_completion_or_cancels(linux_tmp_path: Path, monkeypatch, outcome: str) -> None:
    import codex_lite_daemon.app_services as app_services

    monkeypatch.setattr(app_services, "OVERLOAD_RETRY_DELAYS_SECONDS", (0.1,))
    cfg = make_test_config(linux_tmp_path)
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)

    class RetryServer(TurnStartAppServer):
        async def request(self, method, params):
            result = await super().request(method, params)
            if method == "turn/start":
                count = sum(1 for name, _ in self.requests if name == method)
                return {"turn": {"id": f"turn_{count}"}}
            return result

    server = RetryServer()
    threads = AppServerThreadService(projects, chats, messages, TranscriptImportService(cfg, projects, chats), server, make_runtime_settings())
    runs = AppServerRunService(projects, threads, messages, server, 1, make_runtime_settings())
    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "test", "thread_1", utc_now(), utc_now())["id"]
    chats.upsert_provider_thread(project_id, chat_id, "openai", "thread_1", history_initialized=True)
    result = await asyncio.wait_for(runs.start_message_run(project_id, chat_id, "hello"), 3)
    run = runs.runs[result["runId"]]
    queue = server.subscribers[-1]
    await queue.put(AppServerNotification("error", {"threadId": "thread_1", "turnId": "turn_1", "willRetry": False, "error": {"codexErrorInfo": "serverOverloaded", "message": "Selected model is at capacity."}}))
    await asyncio.sleep(0.02)
    assert len([r for r in server.requests if r[0] == "turn/start"]) == 1
    await queue.put(AppServerNotification("turn/completed", {"threadId": "thread_1", "turn": {"id": "turn_1", "status": "failed"}}))
    for _ in range(100):
        if run.overload_retry_waiting:
            break
        await asyncio.sleep(0.005)
    assert run.overload_retry_waiting
    if outcome == "cancel":
        await runs.cancel_run(result["runId"])
        await asyncio.sleep(0.15)
        assert run.status == "cancelled"
        assert len([r for r in server.requests if r[0] == "turn/start"]) == 1
    else:
        for _ in range(100):
            if run.turn_id == "turn_2":
                break
            await asyncio.sleep(0.01)
        assert run.turn_id == "turn_2"
        assert [r for r in server.requests if r[0] == "turn/start"][-1][1]["input"] == [{"type": "text", "text": "つづけて"}]
        if outcome == "exhaust":
            await queue.put(AppServerNotification("error", {"threadId": "thread_1", "turnId": "turn_2", "willRetry": False, "error": {"codexErrorInfo": "serverOverloaded", "message": "Selected model is at capacity."}}))
        await queue.put(AppServerNotification("turn/completed", {"threadId": "thread_1", "turn": {"id": "turn_2", "status": "failed" if outcome == "exhaust" else "completed"}}))
        for _ in range(100):
            if not run.watcher_alive:
                break
            await asyncio.sleep(0.01)
        assert run.status == ("failed" if outcome == "exhaust" else "succeeded")
        if outcome == "exhaust":
            assert "Selected model is at capacity" in run.error
            assert len([r for r in server.requests if r[0] == "turn/start"]) == 2
    for _ in range(100):
        if not run.watcher_alive:
            break
        await asyncio.sleep(0.01)
    assert not run.watcher_alive
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["completed", "interrupted", "failed", "exited"])
async def test_run_terminal_paths_release_thread_and_queue(linux_tmp_path: Path, terminal: str) -> None:
    cfg = make_test_config(linux_tmp_path)
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)

    class ReleasingServer(TurnStartAppServer):
        def __init__(self):
            super().__init__()
            self.released = []
            self.release_done = asyncio.Event()

        async def release_thread_if_unused(self, thread_id):
            assert not self.subscribers
            self.released.append(thread_id)

        async def release_run(self):
            self.release_done.set()

    server = ReleasingServer()
    threads = AppServerThreadService(projects, chats, messages, TranscriptImportService(cfg, projects, chats), server, make_runtime_settings())
    runs = AppServerRunService(projects, threads, messages, server, 1, make_runtime_settings())
    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "test", "thread_1", utc_now(), utc_now())["id"]
    result = await runs.start_message_run(project_id, chat_id, "test")
    event = AppServerNotification("app_server/exited", {}) if terminal == "exited" else AppServerNotification(
        "turn/completed", {"threadId": "thread_1", "turn": {"id": "turn_1", "status": terminal}})
    await server.subscribers[-1].put(event)
    await asyncio.wait_for(server.release_done.wait(), 2)
    assert server.released == ["thread_1"]
    assert runs.runs[result["runId"]].notification_queue is None
    assert runs.runs[result["runId"]].lease_released
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("resolution", ["accept", "decline", "provider", "stop"])
async def test_app_server_command_approval_is_streamed_and_resolved(linux_tmp_path: Path, resolution: str) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = IdleReadAppServer() if resolution == "stop" else TurnStartAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    result = await runs.start_message_run(project_id, chat_id, "hello")
    await app_server.subscribers[-1].put(
        AppServerNotification(
            "item/commandExecution/requestApproval",
            {
                "threadId": "thread_1",
                "turnId": "turn_1",
                "itemId": "item_1",
                "command": "npm test",
                "cwd": str(project_dir),
                "availableDecisions": ["accept", "decline", "cancel"],
                SERVER_REQUEST_ID_KEY: 71,
            },
        )
    )
    await asyncio.sleep(0)

    events = []
    async for event in runs.stream_events(result["runId"]):
        events.append(event)
        if "event: approval" in event:
            break

    assert any('"requestId": "71"' in event and '"command": "npm test"' in event for event in events)
    assert runs.list_run_diagnostics()[0]["pendingApprovals"] == [
        {
            "requestId": "71",
            "method": "item/commandExecution/requestApproval",
            "itemId": "item_1",
        }
    ]

    run_id = result["runId"]
    pending = runs.get_run(run_id)
    assert pending["pendingApprovals"][0]["availableDecisions"] == ["accept", "decline", "cancel"]
    gateway = RemoteGateway(db, projects, chats, threads, SimpleNamespace(), runs, make_runtime_settings(), transcripts, True)

    with pytest.raises(AppError) as unsupported:
        await gateway.execute("web-persistent", "resolve_approval", {"runId": run_id, "requestId": "71", "decision": "acceptAlways"})
    assert unsupported.value.code == "approval_decision_unavailable"
    assert app_server.server_responses == []

    async def web_decision(decision):
        return await gateway.execute("web-decision", "resolve_approval", {"runId": run_id, "requestId": "71", "decision": decision})

    if resolution in {"accept", "decline"}:
        original_respond = app_server.respond_server_request
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed_respond(request_id, decision):
            entered.set()
            await release.wait()
            await original_respond(request_id, decision)

        app_server.respond_server_request = delayed_respond
        first = asyncio.create_task(runs.resolve_approval(run_id, "71", "accept") if resolution == "accept" else web_decision("decline"))
        await asyncio.wait_for(entered.wait(), 2)
        second = asyncio.create_task(web_decision("decline") if resolution == "accept" else runs.resolve_approval(run_id, "71", "accept"))
        await asyncio.sleep(0)
        release.set()
        resolved = await asyncio.wait_for(first, 2)
        with pytest.raises(AppError) as duplicate:
            await asyncio.wait_for(second, 2)
        assert duplicate.value.code == "approval_not_found"
        assert resolved["status"] == "running" and resolved["eventSequence"] > pending["eventSequence"]
        assert app_server.server_responses == [(71, {"decision": resolution})]
    elif resolution == "provider":
        await app_server.subscribers[-1].put(AppServerNotification("serverRequest/resolved", {"threadId": "thread_1", "requestId": 71}))
        assert app_server.server_responses == []
    else:
        original_request = app_server.request
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed_request(method, params):
            if method == "turn/interrupt":
                entered.set()
                await release.wait()
            return await original_request(method, params)

        app_server.request = delayed_request
        stopping = asyncio.create_task(gateway.execute("web-stop", "cancel_run", {"runId": run_id}))
        await asyncio.wait_for(entered.wait(), 2)
        late_decision = asyncio.create_task(runs.resolve_approval(run_id, "71", "accept"))
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(stopping, 2)
        with pytest.raises(AppError) as too_late:
            await asyncio.wait_for(late_decision, 2)
        assert too_late.value.code == "approval_failed"
        assert app_server.server_responses == []
        assert ("turn/interrupt", {"threadId": "thread_1", "turnId": "turn_1"}) in app_server.requests

    stream = runs.stream_events(run_id, after_sequence=pending["eventSequence"])
    try:
        assert "event: instructions" in await asyncio.wait_for(anext(stream), 2)
        event = await asyncio.wait_for(anext(stream), 2)
        if resolution == "stop":
            assert "event: done" in event and '"status": "cancelled"' in event
        else:
            assert "event: progress" in event and '"requestId": "71"' in event
    finally:
        await stream.aclose()
        await runs.close_watchers()
    assert runs.list_run_diagnostics()[0]["pendingApprovals"] == []
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "turn_status", "expected_method", "delete_result"), [
    ("archive", "completed", "thread/archive", "success"),
    ("delete", "completed", "thread/delete", "success"),
    ("delete", "completed", "thread/delete", "deleted_before_timeout"),
    ("delete", "completed", "thread/delete", "deleted_after_timeout"),
    ("delete", "failed", None, "success"),
])
async def test_chat_handoff_uses_confirmed_summary_and_keeps_automation(
    linux_tmp_path: Path, action: str, turn_status: str, expected_method: str | None, delete_result: str,
) -> None:
    def delete_native_metadata() -> None:
        with sqlite3.connect(cfg.codex_sqlite_home / "state_5.sqlite") as native:
            native.execute("DELETE FROM threads WHERE id='old_thread'")

    class HandoffAppServer(TurnStartAppServer):
        async def request(self, method: str, params: dict, timeout: float | None = None) -> dict:
            if method == "thread/start":
                self.requests.append((method, params))
                return {"thread": {"id": "new_thread"}}
            if method == "thread/archive":
                archived_transcript.parent.mkdir()
                transcript.rename(archived_transcript)
            if method == "thread/unarchive":
                self.requests.append((method, params))
                archived_transcript.rename(transcript)
                return {"thread": {"id": params["threadId"], "path": str(transcript)}}
            if method == "thread/delete":
                assert timeout == 120
                if delete_result != "success":
                    self.requests.append((method, params))
                    if delete_result == "deleted_before_timeout":
                        transcript.unlink()
                        delete_native_metadata()
                    raise AppError("app_server_timeout", "Codex app-server request timed out: thread/delete", 504)
            return await super().request(method, params)

    cfg = make_test_config(linux_tmp_path)
    project_path = linux_tmp_path / "project"
    project_path.mkdir()
    transcript = cfg.codex_home / "sessions" / "rollout-2026-11-26T00-00-00-old_thread.jsonl"
    archived_transcript = cfg.codex_home / "archived_sessions" / transcript.name
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json_line({"type": "session_meta", "payload": {"id": "old_thread", "cwd": str(project_path)}}), encoding="utf-8")
    write_codex_state_db(cfg, [
        ("old_thread", str(project_path), "継続作業", str(transcript), 0, 1_782_550_800_000, 1_782_550_801_000, None),
    ])
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    automations = AutomationService(db, projects, chats)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))
    server = HandoffAppServer()
    settings = make_runtime_settings()
    threads = AppServerThreadService(projects, chats, messages, transcripts, server, settings)
    runs = AppServerRunService(projects, threads, messages, server, 1, settings, db=db)
    project_id = projects.create_project(str(project_path))["id"]
    chat_id = chats.upsert_chat_index(project_id, "old_thread", "継続作業", "old_thread", utc_now(), utc_now(), str(transcript))["id"]
    original = messages.insert_message(chat_id, "user", "繰り返し実行する際は差分を確認する。", kind="instruction")
    automation = automations.create_automation(project_id, chat_id, "確認", "差分を確認する", 60, True)
    summary = "既存の作業を続け、繰り返し実行する際は差分を確認する。"

    async def wait_for_submission(run_id: str) -> asyncio.Queue:
        task = runs._submission_tasks.get(run_id)
        if task:
            await asyncio.wait_for(task, timeout=2)
        assert runs.get_run(run_id)["status"] == "running"
        return server.subscribers[-1]

    async def wait_for_watcher() -> None:
        await asyncio.wait_for(asyncio.gather(*runs._watcher_tasks), timeout=2)

    try:
        with pytest.raises(AppError, match="直前の引き継ぎ要約"):
            await runs.confirm_handoff(project_id, chat_id, "missing", action)
        preview = await runs.start_handoff_preview(project_id, chat_id)
        queue = await wait_for_submission(preview["runId"])
        await queue.put(AppServerNotification("item/completed", {
            "threadId": "old_thread", "turnId": "turn_1",
            "item": {"id": "summary", "type": "agentMessage", "phase": "final_answer", "text": summary},
        }))
        await queue.put(AppServerNotification("turn/completed", {
            "threadId": "old_thread", "turn": {"id": "turn_1", "status": "completed"},
        }))
        await wait_for_watcher()
        assert not any(method == "thread/start" for method, _ in server.requests)

        accepted = await runs.confirm_handoff(project_id, chat_id, preview["runId"], action, request_id="confirmed-handoff")
        queue = await wait_for_submission(accepted["runId"])
        assert chats.get_chat_row(project_id, chat_id)["codex_session_id"] == "old_thread"
        assert not any(method in {"thread/archive", "thread/delete"} for method, _ in server.requests)
        seed = next(params["input"][0]["text"] for method, params in server.requests
                    if method == "turn/start" and params["threadId"] == "new_thread")
        assert seed.endswith(summary)
        await queue.put(AppServerNotification("turn/completed", {
            "threadId": "new_thread", "turn": {"id": "turn_1", "status": turn_status},
        }))
        await wait_for_watcher()

        assert automations.get_automation(project_id, chat_id, automation["id"]) == automation
        assert [chat["id"] for chat in chats.list_chats(project_id)] == [chat_id]
        previous_actions = [(method, params["threadId"]) for method, params in server.requests
                            if method in {"thread/archive", "thread/delete"}]
        if expected_method is None:
            assert previous_actions == []
            assert chats.get_chat_row(project_id, chat_id)["codex_session_id"] == "old_thread"
            assert original["id"] in {row["id"] for row in messages.list_messages(project_id, chat_id)}
        else:
            assert previous_actions == [(expected_method, "old_thread")]
            assert chats.get_chat_row(project_id, chat_id)["codex_session_id"] == "new_thread"
            new_messages = [row["content"] for row in messages.list_messages(project_id, chat_id)]
            if delete_result == "deleted_after_timeout":
                assert len(new_messages) == 2 and new_messages[0] == seed and "削除の完了を確認できません" in new_messages[1]
                threads.reconcile_handoff_delete_timeouts()
                assert len(threads.list_archived_histories(project_id)) == 1
                archived_rollout = cfg.codex_home / "archived_sessions" / transcript.name
                archived_rollout.parent.mkdir()
                transcript.rename(archived_rollout)
                delete_native_metadata()
                threads.reconcile_handoff_delete_timeouts()
                assert len(threads.list_archived_histories(project_id)) == 1
                archived_rollout.unlink()
                threads.reconcile_handoff_delete_timeouts()
                assert server.requests.count(("thread/delete", {"threadId": "old_thread"})) == 1
            else:
                assert new_messages == [seed]
            assert db.fetchone("SELECT 1 FROM handoff_hidden_threads WHERE thread_id='old_thread'")
            assert not db.fetchone("SELECT 1 FROM handoff_hidden_threads WHERE thread_id='new_thread'")
            assert chats.archive_confirmed_imported_chats(project_id, {"old_thread"}) == 0
            archived = threads.list_archived_histories(project_id)
            assert [row["title"] for row in archived] == (["継続作業"] if action == "archive" else [])
            repeated = await runs.confirm_handoff(project_id, chat_id, preview["runId"], action, request_id="confirmed-handoff")
            assert repeated["runId"] == accepted["runId"]
            if action == "archive":
                restored = await threads.restore_archived_history(project_id, archived[0]["id"])
                assert restored["id"] != chat_id and restored["codexSessionId"] == "old_thread"
                assert chats.get_chat_row(project_id, chat_id)["codex_session_id"] == "new_thread"
                assert automations.list_automations(project_id, restored["id"]) == []
                assert len(chats.list_chats(project_id)) == 2
                assert chats.archive_confirmed_imported_chats(project_id, {"old_thread"}) == 1
                assert [row["id"] for row in chats.list_chats(project_id)] == [chat_id]
                await threads.delete_archived_history(project_id, restored["id"])
                assert server.requests[-1] == ("thread/delete", {"threadId": "old_thread"})
                assert threads.list_archived_histories(project_id) == []
                assert automations.get_automation(project_id, chat_id, automation["id"]) == automation
    finally:
        await runs.close_submissions()
        await runs.close_watchers()
        await runs.flush_events()
        db.close()


@pytest.mark.asyncio
async def test_windows_history_import_size_and_restore_use_only_the_configured_home(linux_tmp_path: Path, monkeypatch) -> None:
    cfg = replace(make_test_config(linux_tmp_path), wsl_distro_name="TestDistro")
    project_path = linux_tmp_path / "native-project"
    project_path.mkdir()
    home = linux_tmp_path / "windows-home"
    monkeypatch.setattr("codex_lite_daemon.transcript_import.windows_history_home", lambda: home)
    thread_id = "00000000-0000-0000-0000-000000000001"
    folder = home / "sessions" / "2026" / "12" / "27"
    folder.mkdir(parents=True)
    active = folder / f"rollout-test-{thread_id}.jsonl"
    active.write_text(json_line({"type": "session_meta", "payload": {"id": thread_id, "cwd": str(project_path)}}), encoding="utf-8")
    archived = home / "archived_sessions" / active.name
    archived.parent.mkdir()

    def unc(path):
        return "\\\\wsl.localhost\\TestDistro" + str(path).replace("/", "\\")

    class Server(TurnStartAppServer):
        async def request(self, method, params):
            if method == "thread/list":
                return {"data": [{"id": thread_id, "cwd": unc(project_path), "name": "Imported native", "path": unc(active)}]}
            if method == "thread/unarchive":
                assert params == {"threadId": thread_id}
                archived.rename(active)
                return {"thread": {"id": thread_id, "path": unc(active)}}
            return await super().request(method, params)

    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats)
    native_server = Server()
    pool = SimpleNamespace(client_for_provider=lambda provider: {"windows-openai": native_server}[provider])
    threads = AppServerThreadService(projects, chats, MessageService(db, chats), transcripts, pool, make_runtime_settings())
    try:
        native = await threads.windows_import_candidates([str(project_path)])
        assert transcripts.list_project_candidates(native)[0]["path"] == str(project_path)
        assert projects.list_projects() == []
        project = transcripts.import_project_candidates([str(project_path)], native)[0]["id"]
        assert chats.get_provider_thread(project, thread_id, "windows-openai")["thread_id"] == thread_id
        assert chats.get_windows_execution(thread_id)["enabled"]
        assert threads.history_size(project, thread_id)["totalBytes"] == active.stat().st_size
        chats.archive_chat(project, thread_id)
        active.rename(archived)
        assert threads.list_archived_histories(project)[0]["totalBytes"] == archived.stat().st_size
        assert (await threads.restore_archived_history(project, thread_id))["canContinue"]
        assert active.exists()
        escaped = folder / "rollout-external-00000000-0000-0000-0000-000000000002.jsonl"
        escaped.symlink_to(Path(__file__))
        assert transcripts.windows_history_path("00000000-0000-0000-0000-000000000002", str(escaped)) is None
    finally:
        db.close()


@pytest.mark.asyncio
async def test_windows_subagent_projection_and_safe_archive_use_native_metadata(linux_tmp_path: Path, monkeypatch) -> None:
    cfg = replace(make_test_config(linux_tmp_path), wsl_distro_name="TestDistro")
    project_path = linux_tmp_path / "project"
    project_path.mkdir()
    home = linux_tmp_path / "windows-home"
    monkeypatch.setattr("codex_lite_daemon.transcript_import.windows_history_home", lambda: home)
    child_id = "00000000-0000-0000-0000-000000000003"
    child_file = home / "sessions" / "2026" / "12" / "27" / f"rollout-test-{child_id}.jsonl"
    child_file.parent.mkdir(parents=True)
    child_file.touch()
    def unc(path):
        return "\\\\wsl.localhost\\TestDistro" + str(path).replace("/", "\\")

    child = {"id": child_id, "parentThreadId": "native-parent", "cwd": unc(project_path), "path": unc(child_file),
             "name": "Child", "status": {"type": "idle"}}

    class Server(TurnStartAppServer):
        is_running = True

        async def request(self, method, params):
            self.requests.append((method, params))
            if method == "thread/list":
                assert params["currentAccountOnly"] and params["sourceKinds"]
                return {"data": [] if params["archived"] else [child]}
            if method == "thread/read":
                return {"thread": child}
            if method == "thread/backgroundTerminals/list":
                return {"data": []}
            return {}

        request_if_running = request

    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    server = Server()
    pool = SimpleNamespace(client_for_provider=lambda provider: {"windows-openai": server}[provider])
    settings = make_runtime_settings()
    threads = AppServerThreadService(projects, chats, messages, transcripts, pool, settings)
    runs = AppServerRunService(projects, threads, messages, pool, 1, settings, db=db)
    try:
        project = projects.create_project(str(project_path))["id"]
        chat = chats.create_chat(project, "Parent")["id"]
        chats.upsert_provider_thread(project, chat, "windows-openai", "native-parent")
        visible = await threads.list_chats(project, sync=True)
        assert next(row for row in visible if row["id"] == child_id)["parentThreadId"] == chat
        assert await threads.chat_subagent_targets(project, chat) == {"archivableIds": [child_id], "deletableIds": [child_id]}
        active = app_services.AppServerActiveRun("native-parent", "turn", chat, provider="windows-openai")
        await runs._archive_finished_subagent(server, active, child_id)
        assert ("thread/archive", {"threadId": child_id}) in server.requests
        assert chats.get_chat_row(project, child_id)["archived_at"]
    finally:
        db.close()


@pytest.mark.asyncio
async def test_windows_handoff_keeps_the_preview_execution_settings(linux_tmp_path: Path, monkeypatch) -> None:
    app = create_app(make_test_config(linux_tmp_path))
    gateway = app.state.remote_gateway
    project = gateway.projects.create_project(str(linux_tmp_path))
    chat = gateway.chats.create_chat(project["id"], "Windows handoff")
    gateway.chats.set_windows_execution(chat["id"], True, "native", "high")
    sent = []

    async def submit(*args, **kwargs):
        sent.append(kwargs)
        return {}

    monkeypatch.setattr(gateway.app_runs, "submit_message", submit)
    await gateway.app_runs.start_handoff_preview(project["id"], chat["id"])
    app.state.db.execute(
        "INSERT INTO runs(id, chat_id, status, accepted_model, accepted_reasoning_effort) VALUES ('native-preview', ?, 'succeeded', 'windows-openai:native', 'high')",
        (chat["id"],),
    )
    gateway.chats.set_windows_execution(chat["id"], False, "other", "low")
    await gateway.app_runs.confirm_handoff(project["id"], chat["id"], "native-preview", "archive")
    assert all(entry["requested_model"] == "windows-openai:native" and entry["requested_effort"] == "high" for entry in sent)
    assert sent[0]["handoff_preview"] is True
    assert sent[1]["handoff_confirmation"] == ("native-preview", "archive")


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_rollout", [False, True])
async def test_history_sizes_and_permanent_archive_deletion(linux_tmp_path: Path, missing_rollout: bool) -> None:
    cfg = make_test_config(linux_tmp_path)
    project_path = linux_tmp_path / "project"
    project_path.mkdir()
    active_path = cfg.codex_home / "sessions" / "active.jsonl"
    archived_path = cfg.codex_home / "archived_sessions" / "archived.jsonl"
    for path, thread_id in [(active_path, "active"), (archived_path, "archived")]:
        path.parent.mkdir(parents=True)
        path.write_text(json_line({"type": "session_meta", "payload": {"id": thread_id, "cwd": str(project_path)}}),
                        encoding="utf-8")
    write_codex_state_db(cfg, [
        ("active", str(project_path), "Active", str(active_path), 0, 1_782_550_800_000, 1_782_550_801_000, None),
        ("archived", str(project_path), "Archived", str(archived_path), 1, 1_782_550_800_000, 1_782_550_801_000, 1_782_550_802_000),
    ])

    class DeleteAppServer(TurnStartAppServer):
        async def request(self, method: str, params: dict, timeout: float | None = None) -> dict:
            result = await super().request(method, params)
            if method == "thread/delete":
                assert timeout == 120
                assert params["threadId"] == "archived"
                if missing_rollout:
                    raise AppError("app_server_error", "no rollout found for thread id archived", 502)
                archived_path.unlink()
            return result

    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))
    threads = AppServerThreadService(projects, chats, MessageService(db, chats), transcripts, DeleteAppServer(), make_runtime_settings())
    try:
        project = projects.create_project(str(project_path))
        project_id = project["id"]
        transcripts.index_project(project)
        chats.upsert_provider_thread(project_id, "active", "openai", "active", history_initialized=True)
        chats.upsert_provider_thread(project_id, "active", "deepseek", "active", history_initialized=True)
        size = active_path.stat().st_size
        assert threads.history_size(project_id, "active") == {
            "totalBytes": size, "files": [{"provider": "openai", "bytes": size}],
        }
        archived = threads.list_archived_histories(project_id)
        assert [(row["id"], row["totalBytes"]) for row in archived] == [("archived", archived_path.stat().st_size)]
        with pytest.raises(AppError, match="アーカイブ済み履歴が見つかりません"):
            await threads.delete_archived_history(project_id, "active")
        chats.upsert_chat_index(project_id, "archived", "Archived", "archived", utc_now(), utc_now(),
                               str(archived_path), utc_now(), True, False)
        chats.upsert_provider_thread(project_id, "active", "openai", "archived", history_initialized=True)
        with pytest.raises(AppError, match="同じ履歴"):
            await threads.delete_archived_history(project_id, "archived")
        chats.upsert_provider_thread(project_id, "active", "openai", "active", history_initialized=True)
        if missing_rollout:
            with sqlite3.connect(cfg.codex_sqlite_home / "state_5.sqlite") as native:
                native.execute("DELETE FROM threads WHERE id='archived'")
            with pytest.raises(AppError, match="no rollout found"):
                await threads.delete_archived_history(project_id, "archived")
            assert [row["id"] for row in threads.list_archived_histories(project_id)] == ["archived"]
            archived_path.unlink()
        assert await threads.delete_archived_history(project_id, "archived") == {"deleted": True}
        assert threads.list_archived_histories(project_id) == []
        assert active_path.is_file()
        assert not archived_path.exists()
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("registered", [False, True])
async def test_restore_archived_history_to_project(linux_tmp_path: Path, registered: bool, monkeypatch) -> None:
    base = make_test_config(linux_tmp_path)
    cfg = Config(**(base.__dict__ | {"runner_mode": "app-server"}))
    project_path = linux_tmp_path / "project"
    project_path.mkdir()
    thread_id = "restored_thread"
    archived = cfg.codex_home / "archived_sessions" / f"rollout-2026-11-25T00-00-00-{thread_id}.jsonl"
    active = cfg.codex_home / "sessions" / archived.name
    archived.parent.mkdir(parents=True)
    active.parent.mkdir()
    archived.write_text(json_line({"type": "session_meta", "payload": {"id": thread_id, "cwd": str(project_path)}}), encoding="utf-8")
    write_codex_state_db(cfg, [
        (thread_id, str(project_path), "Restore me", str(archived), 1, 1_782_550_800_000, 1_782_550_801_000, 1_782_550_802_000),
    ])
    requests = []

    async def request(self, method, params=None):
        requests.append((method, params))
        assert method == "thread/unarchive"
        archived.rename(active)
        with sqlite3.connect(cfg.codex_sqlite_home / "state_5.sqlite") as native:
            native.execute("UPDATE threads SET archived=0, archived_at_ms=NULL, rollout_path=? WHERE id=?", (str(active), thread_id))
        return {"thread": {"id": thread_id, "path": str(active)}}

    monkeypatch.setattr(AppServerClient, "request", request)
    app = create_app(cfg)
    db = app.state.db
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    project_id = projects.create_project(str(project_path))["id"]
    automations = AutomationService(db, projects, chats)
    rule = None
    if registered:
        chats.upsert_chat_index(project_id, thread_id, "Restore me", thread_id, utc_now(), utc_now(),
                               str(archived))
        rule = automations.create_automation(project_id, thread_id, "Existing", "Prompt", 60, True)
        chats.archive_chat(project_id, thread_id)
    path = f"/projects/{project_id}"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert [row["id"] for row in (await client.get(f"{path}/archived-histories")).json()] == [thread_id]
            response = await client.post(f"{path}/archived-histories/{thread_id}/restore", json={})
            assert response.status_code == 200
            assert response.json()["id"] == thread_id
            assert [row["id"] for row in (await client.get(f"{path}/chats?sync=true")).json()] == [thread_id]
            assert (await client.get(f"{path}/archived-histories")).json() == []
        assert requests == [("thread/unarchive", {"threadId": thread_id})]
        assert chats.get_chat_row(project_id, thread_id)["transcript_path"] == str(active)
        if rule is not None:
            assert automations.get_automation(project_id, thread_id, rule["id"]) == rule
    finally:
        db.close()


@pytest.mark.asyncio
async def test_app_server_dynamic_tool_call_creates_automation_and_responds(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    automations = AutomationService(db, projects, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = TurnStartAppServer()
    dynamic_tools = CodexLiteDynamicTools(chats, automations)
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings(), dynamic_tools=dynamic_tools)  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings(), dynamic_tools=dynamic_tools)  # type: ignore[arg-type]

    try:
        project_id = projects.create_project(str(project_dir))["id"]
        chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
        result = await runs.start_message_run(project_id, chat_id, "毎朝9時30分にテスト結果を確認して")
        await app_server.subscribers[-1].put(
            AppServerNotification(
                "item/tool/call",
                {
                    "threadId": "thread_1",
                    "turnId": "turn_1",
                    "callId": "call_1",
                    "tool": CREATE_AUTOMATION_TOOL,
                    "arguments": {
                        "name": "毎朝のテスト確認",
                        "prompt": "テスト結果を確認してください。",
                        "schedule_kind": "daily_time",
                        "schedule_value": 570,
                        "enabled": True,
                    },
                    SERVER_REQUEST_ID_KEY: 72,
                },
            )
        )

        events = []
        async for event in runs.stream_events(result["runId"]):
            events.append(event)
            if f"item/tool/call/{CREATE_AUTOMATION_TOOL}" in event:
                break

        assert app_server.server_rejections == []
        assert app_server.server_responses[0][0] == 72
        assert app_server.server_responses[0][1]["success"] is True
        assert [(item["name"], item["scheduleKind"], item["intervalMinutes"]) for item in automations.list_automations(project_id, chat_id)] == [
            ("毎朝のテスト確認", "daily_time", 570)
        ]

        await app_server.subscribers[-1].put(
            AppServerNotification(
                "turn/completed",
                {"threadId": "thread_1", "turn": {"id": "turn_1", "status": "completed"}},
            )
        )
        await asyncio.sleep(0)
    finally:
        db.close()


@pytest.mark.asyncio
async def test_app_server_idle_state_recovers_missing_completed_notification(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_services, "REASONING_PROGRESS_BATCH_SECONDS", 0.005)
    monkeypatch.setattr(app_services, "RUN_STATE_RECONCILE_SECONDS", 0.01)
    monkeypatch.setattr(app_services, "IDLE_RECONCILE_NOTIFICATION_GRACE_SECONDS", 0.005)
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = IdleReadAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    result = await runs.start_message_run(project_id, chat_id, "hello")

    events = []
    async for event in runs.stream_events(result["runId"]):
        events.append(event)
        if "event: done" in event:
            break

    assert any('"status": "succeeded"' in event for event in events)
    assert runs.get_run(result["runId"])["status"] == "succeeded"
    db.close()


@pytest.mark.asyncio
async def test_app_server_idle_state_drains_queued_final_notifications_before_recovery(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_services, "REASONING_PROGRESS_BATCH_SECONDS", 0.005)
    monkeypatch.setattr(app_services, "RUN_STATE_RECONCILE_SECONDS", 0.01)
    monkeypatch.setattr(app_services, "IDLE_RECONCILE_NOTIFICATION_GRACE_SECONDS", 0.005)
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = IdleReadWithPendingFinalAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    result = await runs.start_message_run(project_id, chat_id, "hello")

    events = []
    async for event in runs.stream_events(result["runId"]):
        events.append(event)
        if "event: done" in event:
            break

    stored = messages.list_messages(project_id, chat_id)
    assert runs.get_run(result["runId"])["terminalReason"] == "turn_completed:completed"
    assert [(message["role"], message["content"]) for message in stored if message["role"] == "assistant"] == [
        ("assistant", "末尾まで届いた回答です。")
    ]
    db.close()


@pytest.mark.asyncio
async def test_app_server_reconcile_failure_keeps_watcher_alive(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_services, "REASONING_PROGRESS_BATCH_SECONDS", 0.005)
    monkeypatch.setattr(app_services, "RUN_STATE_RECONCILE_SECONDS", 0.01)
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = FlakyReadAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings(), db=db)  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    result = await runs.start_message_run(project_id, chat_id, "hello")
    await asyncio.sleep(0.04)

    active = runs.get_run(result["runId"])
    assert active["status"] == "running"
    assert active["watcherAlive"] is True
    assert active["lastReconcileError"] == "temporary thread/read failure"
    assert db.fetchone("SELECT status, watcher_state FROM runs WHERE id = ?", (result["runId"],)) == {
        "status": "running",
        "watcher_state": "watching",
    }

    await app_server.subscribers[-1].put(
        AppServerNotification(
            "turn/completed",
            {"threadId": "thread_1", "turn": {"id": "turn_1", "status": "completed"}},
        )
    )
    await asyncio.sleep(0)

    finished = db.fetchone("SELECT status, terminal_reason FROM runs WHERE id = ?", (result["runId"],))
    assert finished == {"status": "succeeded", "terminal_reason": "turn_completed:completed"}
    db.close()


@pytest.mark.asyncio
async def test_app_server_event_reconnect_starts_after_snapshot(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = TurnStartAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    result = await runs.start_message_run(project_id, chat_id, "hello")
    snapshot = runs.get_run(result["runId"])["eventSequence"]
    await app_server.subscribers[-1].put(
        AppServerNotification(
            "item/started",
            {"threadId": "thread_1", "turnId": "turn_1", "item": {"id": "item_1", "type": "commandExecution"}},
        )
    )

    events = []
    async for event in runs.stream_events(result["runId"], after_sequence=snapshot):
        events.append(event)
        if "event: instructions" not in event:
            break

    assert len(events) == 2
    assert "event: instructions" in events[0]
    assert not events[0].startswith("id:")
    assert "event: progress" in events[1]
    assert "event: status" not in events[1]
    db.close()


@pytest.mark.asyncio
async def test_slow_chat_reconciliation_does_not_block_another_chat_send(linux_tmp_path: Path, monkeypatch) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    entered = asyncio.Event()
    release = asyncio.Event()

    class SlowInspect(ActiveTurnInspectAppServer):
        async def request(self, method: str, params: dict) -> dict:
            if method == "thread/read":
                entered.set()
                await release.wait()
                return {"thread": {"status": {"type": "idle"}}}
            return await super().request(method, params)

    server = SlowInspect()
    threads = AppServerThreadService(projects, chats, messages, TranscriptImportService(cfg, projects, chats), server, make_runtime_settings())
    runs = AppServerRunService(projects, threads, messages, server, max_concurrent_runs=2, settings=make_runtime_settings(), db=db)
    project_id = projects.create_project(str(project_dir))["id"]
    old_chat = chats.upsert_chat_index(project_id, "old-thread", "old", "old-thread", utc_now(), utc_now())["id"]
    chats.upsert_provider_thread(project_id, old_chat, "openai", "old-thread", history_initialized=True)
    new_chat = chats.create_chat(project_id, "new")["id"]

    async def accept(*args):
        return {"runId": "accepted"}

    monkeypatch.setattr(runs, "_start_message_run_reserved", accept)
    inspection = asyncio.create_task(runs.reconcile_chat_runtime(project_id, old_chat))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        result = await asyncio.wait_for(runs.start_message_run(project_id, new_chat, "hello"), 1)
        assert result["runId"] == "accepted"
        assert not inspection.done()
        assert not runs._starting_chats
    finally:
        release.set()
        await inspection
        db.close()


@pytest.mark.asyncio
async def test_submission_is_saved_before_slow_start_and_deduplicated(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    server = DelayedTurnStartAppServer()
    threads = AppServerThreadService(projects, chats, messages, TranscriptImportService(cfg, projects, chats), server, make_runtime_settings())
    runs = AppServerRunService(projects, threads, messages, server, max_concurrent_runs=2, settings=make_runtime_settings(), db=db)
    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    chats.upsert_provider_thread(project_id, chat_id, "openai", "thread_1", history_initialized=True)
    try:
        execute = db.execute

        def reject_receipt(sql, params=()):
            if sql.startswith("INSERT INTO submission_receipts"):
                raise OSError("receipt storage failed")
            return execute(sql, params)

        with monkeypatch.context() as patch:
            patch.setattr(db, "execute", reject_receipt)
            with pytest.raises(OSError, match="receipt storage failed"):
                await runs.submit_message(project_id, chat_id, "hello", request_id="request-1")
        assert messages.list_messages(project_id, chat_id) == []
        assert db.fetchall("SELECT id FROM runs") == []
        assert not runs._submission_tasks
        assert messages.get_submission_receipt(project_id, chat_id, "request-1") is None
        receipt = await asyncio.wait_for(runs.submit_message(project_id, chat_id, "hello", request_id="request-1"), 1)
        await asyncio.wait_for(server.turn_start_entered.wait(), 1)
        assert receipt["status"] == "queued"
        assert runs.list_active_runs()[0]["id"] == receipt["runId"]
        stored = messages.list_messages(project_id, chat_id)
        assert len(stored) == 1
        assert stored[0]["createdAt"] == receipt["createdAt"]
        assert stored[0]["runId"] == receipt["runId"]
        assert await runs.submit_message(project_id, chat_id, "hello", request_id="request-1") == receipt
        assert messages.get_submission_receipt(project_id, chat_id, "request-1") == receipt
        assert len(messages.list_messages(project_id, chat_id)) == 1
        with pytest.raises(AppError) as conflict:
            await runs.submit_message(project_id, chat_id, "different", request_id="request-1")
        assert conflict.value.code == "request_id_conflict"
        with pytest.raises(AppError) as active:
            await runs.submit_message(project_id, chat_id, "second")
        assert active.value.code == "run_already_active_in_chat"
        second_chat = chats.create_chat(project_id, "second")["id"]
        assert messages.get_submission_receipt(project_id, second_chat, "request-1") is None
        second = await asyncio.wait_for(runs.submit_message(project_id, second_chat, "independent"), 1)
        assert second["status"] == "queued"
        assert second["runId"] != receipt["runId"]
        assert len(runs.list_active_runs()) == 2
        # A client disconnect cannot cancel daemon-owned work. Explicit shutdown
        # does terminate startup and leaves a replayable terminal result.
        await runs.close_submissions()
        assert runs.get_run(receipt["runId"])["status"] == "cancelled"
        assert not runs._starting_chats
        assert not runs._submission_tasks
        journal = runs.events.replay_history(receipt["runId"])
        assert [event["event"] for event in journal] == ["status", "error"]
        assert all(event["data"]["occurredAt"] >= receipt["createdAt"] for event in journal)
        assert messages.get_submission_receipt(project_id, chat_id, "request-1")["status"] == "cancelled"
        # Even when all status/output events have already been acknowledged,
        # a new desktop subscriber receives the canonical human instruction.
        stream = runs.stream_events(receipt["runId"], after_sequence=journal[-1]["sequence"])
        first = await anext(stream)
        assert first.startswith("event: instructions\n")
        instruction = json.loads(first.split("data: ", 1)[1])["messages"][0]
        assert instruction["id"] == receipt["messageId"]
        assert instruction["requestId"] == "request-1"
        assert instruction["createdAt"] == receipt["createdAt"]
        assert instruction["content"] == "hello"
        await stream.aclose()
    finally:
        await runs.close_submissions()
        await runs.events.flush()
        db.close()


@pytest.mark.asyncio
async def test_app_server_adopts_untracked_active_turn(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = ActiveTurnInspectAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings(), db=db)  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    chats.upsert_provider_thread(project_id, chat_id, "openai", "thread_1", history_initialized=True)

    await runs.reconcile_chat_runtime(project_id, chat_id)

    active = runs.list_active_runs()
    assert len(active) == 1
    assert active[0]["chatId"] == chat_id
    assert active[0]["threadId"] == "thread_1"
    assert active[0]["turnId"] == "turn_active"
    assert active[0]["adopted"] is True
    assert runs.list_untracked_threads() == []
    assert ("thread/turns/list", {"threadId": "thread_1", "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded"}) in app_server.requests

    await app_server.subscribers[-1].put(
        AppServerNotification(
            "turn/completed",
            {"threadId": "thread_1", "turn": {"id": "turn_active", "status": "completed"}},
        )
    )
    await asyncio.sleep(0)
    assert runs.get_run(active[0]["id"])["status"] == "succeeded"
    assert messages.list_messages(project_id, chat_id) == []

    recreated_runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings(), db=db)  # type: ignore[arg-type]
    assert recreated_runs.get_run(active[0]["id"])["status"] == "succeeded"
    replayed = []
    async for event in recreated_runs.stream_events(active[0]["id"], after_sequence=0):
        replayed.append(event)
    assert any("app_server/run_adopted" in event for event in replayed)
    assert any("event: done" in event for event in replayed)
    db.close()


@pytest.mark.asyncio
async def test_app_server_does_not_adopt_turn_while_same_chat_is_starting(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = DelayedTurnStartAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=2, settings=make_runtime_settings(), db=db)  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    chats.upsert_provider_thread(project_id, chat_id, "openai", "thread_1", history_initialized=True)

    start_task = asyncio.create_task(runs.start_message_run(project_id, chat_id, "hello"))
    await asyncio.wait_for(app_server.turn_start_entered.wait(), timeout=1)
    await runs.reconcile_chat_runtime(project_id, chat_id)

    assert runs.list_active_runs() == []
    assert not any(method == "thread/turns/list" for method, _ in app_server.requests)

    app_server.allow_turn_start.set()
    result = await asyncio.wait_for(start_task, timeout=1)
    active = runs.list_active_runs()
    assert len(active) == 1
    assert active[0]["id"] == result["runId"]
    assert active[0]["adopted"] is False
    db.close()


@pytest.mark.asyncio
async def test_app_server_agent_message_boundary_is_published(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = TurnStartAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    result = await runs.start_message_run(project_id, chat_id, "hello")
    await app_server.subscribers[-1].put(AppServerNotification("item/agentMessage", {"threadId": "thread_1", "turnId": "turn_1"}))

    events = []
    async for event in runs.stream_events(result["runId"]):
        events.append(event)
        if "event: progress" in event:
            break

    assert any("item/agentMessage" in event for event in events)
    db.close()


@pytest.mark.asyncio
async def test_app_server_agent_message_output_keeps_item_phase_and_stores_completed_messages(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = TurnStartAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    result = await runs.start_message_run(project_id, chat_id, "hello")
    queue = app_server.subscribers[-1]
    common = {"threadId": "thread_1", "turnId": "turn_1"}
    await queue.put(AppServerNotification("item/started", {**common, "item": {"id": "comment_1", "type": "agentMessage", "text": "", "phase": "commentary"}}))
    await queue.put(AppServerNotification("item/agentMessage/delta", {**common, "itemId": "comment_1", "delta": "調査します。"}))
    await queue.put(AppServerNotification("item/completed", {**common, "item": {"id": "comment_1", "type": "agentMessage", "text": "調査します。", "phase": "commentary"}}))
    await queue.put(AppServerNotification("item/completed", {**common, "item": {"id": "comment_2", "type": "agentMessage", "text": "修正します。", "phase": "commentary"}}))
    await queue.put(AppServerNotification("item/started", {**common, "item": {"id": "final_1", "type": "agentMessage", "text": "", "phase": "final_answer"}}))
    await queue.put(AppServerNotification("item/agentMessage/delta", {**common, "itemId": "final_1", "delta": "結論です。"}))
    await queue.put(AppServerNotification("item/completed", {**common, "item": {"id": "final_1", "type": "agentMessage", "text": "結論です。", "phase": "final_answer"}}))
    await queue.put(AppServerNotification("item/completed", {**common, "item": {"id": "final_2", "type": "agentMessage", "text": "追加指示後の結論です。", "phase": "final_answer"}}))
    await queue.put(AppServerNotification("turn/completed", {"threadId": "thread_1", "turn": {"id": "turn_1", "status": "completed"}}))

    events = []
    async for event in runs.stream_events(result["runId"]):
        events.append(event)
        if "event: done" in event:
            break

    assert any('"messageId": "comment_1"' in event and '"phase": "commentary"' in event and "調査します。" in event for event in events)
    assert any('"messageId": "comment_2"' in event and '"phase": "commentary"' in event and "修正します。" in event for event in events)
    assert any('"messageId": "final_1"' in event and '"phase": "final_answer"' in event and "結論です。" in event for event in events)
    stored_messages = messages.list_messages(project_id, chat_id)
    assert [(message["role"], message["content"], message["kind"]) for message in stored_messages] == [
        ("user", "hello", "instruction"),
        ("assistant", "調査します。", "work"),
        ("assistant", "修正します。", "work"),
        ("assistant", "結論です。", "conclusion"),
        ("assistant", "追加指示後の結論です。", "conclusion"),
    ]
    db.close()


@pytest.mark.asyncio
async def test_app_server_agent_message_phase_can_arrive_only_with_raw_response_item(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = TurnStartAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    result = await runs.start_message_run(project_id, chat_id, "hello")
    queue = app_server.subscribers[-1]
    common = {"threadId": "thread_1", "turnId": "turn_1"}
    await queue.put(AppServerNotification("item/started", {**common, "item": {"id": "aggregate_1", "type": "agentMessage", "text": "", "phase": None}}))
    await queue.put(AppServerNotification("item/agentMessage/delta", {**common, "itemId": "aggregate_1", "delta": "調査します。"}))
    await queue.put(AppServerNotification("item/agentMessage/delta", {**common, "itemId": "aggregate_1", "delta": "結論です。"}))
    await queue.put(AppServerNotification("item/completed", {**common, "item": {"id": "aggregate_1", "type": "agentMessage", "text": "調査します。結論です。", "phase": "final_answer"}}))
    await queue.put(AppServerNotification("rawResponseItem/completed", {**common, "item": {"id": "raw_comment_1", "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "調査します。"}], "phase": "commentary"}}))
    await queue.put(AppServerNotification("rawResponseItem/completed", {**common, "item": {"id": "raw_final_1", "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "結論です。"}], "phase": "final_answer"}}))
    await queue.put(AppServerNotification("turn/completed", {"threadId": "thread_1", "turn": {"id": "turn_1", "status": "completed"}}))

    events = []
    async for event in runs.stream_events(result["runId"]):
        events.append(event)
        if "event: done" in event:
            break

    assert any('"messageId": "raw_comment_1"' in event and '"phase": "commentary"' in event and "調査します。" in event for event in events)
    assert any('"messageId": "raw_final_1"' in event and '"phase": "final_answer"' in event and "結論です。" in event for event in events)
    assert not any("調査します。結論です。" in event for event in events)
    stored_messages = messages.list_messages(project_id, chat_id)
    assert [(message["role"], message["content"], message["kind"]) for message in stored_messages] == [
        ("user", "hello", "instruction"),
        ("assistant", "調査します。", "work"),
        ("assistant", "結論です。", "conclusion"),
    ]
    db.close()


@pytest.mark.asyncio
async def test_app_server_does_not_join_phase_unknown_items_as_conclusion(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = TurnStartAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    result = await runs.start_message_run(project_id, chat_id, "hello")
    queue = app_server.subscribers[-1]
    common = {"threadId": "thread_1", "turnId": "turn_1"}
    await queue.put(AppServerNotification("item/agentMessage/delta", {**common, "itemId": "unknown_1", "delta": "途中1"}))
    await queue.put(AppServerNotification("item/agentMessage/delta", {**common, "itemId": "unknown_2", "delta": "途中2"}))
    await queue.put(AppServerNotification("turn/completed", {"threadId": "thread_1", "turn": {"id": "turn_1", "status": "completed"}}))

    events = []
    async for event in runs.stream_events(result["runId"]):
        events.append(event)
        if "event: done" in event:
            break

    assert any('"messageId": "unknown_1"' in event and "途中1" in event for event in events)
    assert any('"messageId": "unknown_2"' in event and "途中2" in event for event in events)
    assert not any("途中1途中2" in event for event in events)
    stored_messages = messages.list_messages(project_id, chat_id)
    assert [(message["role"], message["content"], message["kind"]) for message in stored_messages] == [
        ("user", "hello", "instruction"),
    ]
    db.close()


@pytest.mark.asyncio
async def test_app_server_run_steer_failure_does_not_store_message(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = FailingSteerAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    result = await runs.start_message_run(project_id, chat_id, "hello")

    with pytest.raises(AppError):
        await runs.steer_run(result["runId"], "this should fail")
    with pytest.raises(AppError):
        await runs.submit_followup(result["runId"], "this should also fail")

    assert app_server.requests[-1][0] == "turn/steer"
    stored_messages = messages.list_messages(project_id, chat_id)
    assert [message["content"] for message in stored_messages] == ["hello"]
    assert len([request for request in app_server.requests if request[0] == "turn/start"]) == 1
    db.close()


@pytest.mark.asyncio
async def test_app_server_steer_starts_next_turn_when_previous_turn_is_already_idle(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = NoActiveSteerAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    result = await runs.start_message_run(project_id, chat_id, "hello")

    steered = await runs.steer_run(result["runId"], "continue")

    assert steered["status"] == "running"
    assert steered["turnId"] == "turn_2"
    assert app_server.requests[-1] == (
        "turn/start",
        {"threadId": "thread_1", "cwd": str(project_dir), "input": [{"type": "text", "text": "continue"}]},
    )
    assert app_server.replacement_routes == [("thread_1", None)]
    assert app_server.subscriber_routes[app_server.subscribers[-1]] == ("thread_1", "turn_2")

    events = []
    async for event in runs.stream_events(result["runId"]):
        events.append(event)
        if "event: done" in event:
            break

    assert any("replacement answer" in event for event in events)
    assert runs.get_run(result["runId"])["status"] == "succeeded"
    stored_messages = messages.list_messages(project_id, chat_id)
    assert [(message["role"], message["content"]) for message in stored_messages] == [
        ("user", "hello"),
        ("user", "continue"),
        ("assistant", "replacement answer"),
    ]
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["running", "finished", "evicted", "finishes_while_waiting", "completion_in_progress"])
async def test_followup_dispatch_uses_current_state_and_preserves_receipt(linux_tmp_path: Path, state: str) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    server = TurnStartAppServer()
    settings = make_runtime_settings()
    transcripts = TranscriptImportService(cfg, projects, chats)
    threads = AppServerThreadService(projects, chats, messages, transcripts, server, settings)
    runs = AppServerRunService(projects, threads, messages, server, 1, settings, db=db)
    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]

    async def finish(run_id):
        active = runs.runs[run_id]
        await active.notification_queue.put(AppServerNotification("turn/completed", {
            "threadId": active.thread_id, "turn": {"id": active.turn_id, "status": "completed"},
        }))
        async def consume():
            async for _ in runs.stream_events(run_id):
                pass
        await asyncio.wait_for(consume(), 2)

    try:
        first = await runs.start_message_run(project_id, chat_id, "first")
        old_id = first["runId"]
        if state in {"finished", "evicted"}:
            await finish(old_id)
            if state == "evicted":
                del runs.runs[old_id]
        if state == "completion_in_progress":
            entered = asyncio.Event()
            release = asyncio.Event()
            publish = runs.events.publish

            async def paused_done(run_id, event, data):
                if run_id == old_id and event == "done":
                    entered.set()
                    await release.wait()
                return await publish(run_id, event, data)

            runs.events.publish = paused_done
            old = runs.runs[old_id]
            await old.notification_queue.put(AppServerNotification("turn/completed", {
                "threadId": old.thread_id, "turn": {"id": old.turn_id, "status": "completed"},
            }))
            await asyncio.wait_for(entered.wait(), 2)
            pending = asyncio.create_task(runs.submit_followup(old_id, "next", request_id="followup-1"))
            await asyncio.sleep(0)
            assert not pending.done()
            release.set()
            result = await asyncio.wait_for(pending, 2)
        elif state == "finishes_while_waiting":
            old = runs.runs[old_id]
            await old.steer_lock.acquire()
            pending = asyncio.create_task(runs.submit_followup(old_id, "next", request_id="followup-1"))
            await asyncio.sleep(0)
            assert not pending.done()
            old.status = "succeeded"
            runs._finish_run_row(old_id, "succeeded")
            await old.notification_queue.put(AppServerNotification("turn/completed", {
                "threadId": old.thread_id, "turn": {"id": old.turn_id, "status": "completed"},
            }))
            await asyncio.sleep(0)
            old.steer_lock.release()
            result = await pending
        else:
            result = await runs.submit_followup(old_id, "next", request_id="followup-1")
        assert (result["runId"] == old_id) == (state == "running")
        duplicate = await runs.submit_followup(old_id, "next", request_id="followup-1")
        assert duplicate["messageId"] == result["messageId"]
        assert duplicate["runId"] == result["runId"]
        if result["runId"] in runs._submission_tasks:
            await asyncio.wait_for(runs._submission_tasks[result["runId"]], 2)
        assert [m["content"] for m in messages.list_messages(project_id, chat_id)] == ["first", "next"]
        assert len([r for r in server.requests if r[0] == "turn/start"]) == (1 if state == "running" else 2)
        await finish(result["runId"])
        if old_id in runs.runs:
            del runs.runs[old_id]
        # Retrying an acknowledged followup after completion/eviction must not
        # turn it into a new send or conflict with its original receipt hash.
        assert (await runs.submit_followup(old_id, "next", request_id="followup-1"))["messageId"] == result["messageId"]
        with pytest.raises(AppError) as conflict:
            await runs.submit_followup(old_id, "different", request_id="followup-1")
        assert conflict.value.code == "request_id_conflict"
        # The Web gateway also accepts a stale Run ID as the next instruction.
        gateway = RemoteGateway(db, projects, chats, threads, SimpleNamespace(), runs, settings, transcripts, True)
        remote = await gateway.execute("remote-followup", "steer_run", {"projectId": project_id, "chatId": chat_id, "runId": result["runId"], "content": "from web"})
        assert remote["runId"] != result["runId"]
        assert (await gateway.execute("remote-followup", "steer_run", {}))["messageId"] == remote["messageId"]
        await asyncio.wait_for(runs._submission_tasks[remote["runId"]], 2)
        await finish(remote["runId"])
    finally:
        await runs.close_submissions()
        await runs.events.flush()
        db.close()


@pytest.mark.asyncio
async def test_app_server_steer_reports_finished_run_separately(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = TurnStartAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]
    result = await runs.start_message_run(project_id, chat_id, "hello")
    runs.runs[result["runId"]].status = "succeeded"

    with pytest.raises(AppError) as exc:
        await runs.steer_run(result["runId"], "continue")

    assert exc.value.code == "steer_run_finished"
    assert not any(method == "turn/steer" for method, _ in app_server.requests)
    assert [message["content"] for message in messages.list_messages(project_id, chat_id)] == ["hello"]
    db.close()


@pytest.mark.asyncio
async def test_app_server_run_sends_attachments_to_turn(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    image_path = linux_tmp_path / "image.png"
    image_path.write_bytes(b"png")
    note_path = linux_tmp_path / "note.txt"
    note_path.write_text("hello", encoding="utf-8")
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = TurnStartAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "thread_1", "existing", "thread_1", utc_now(), utc_now())["id"]

    await runs.start_message_run(
        project_id,
        chat_id,
        "hello",
        [
            {"path": str(image_path), "name": "image.png", "kind": "image"},
            {"path": str(note_path), "name": "note.txt", "kind": "file"},
        ],
    )

    assert app_server.requests == [
        ("thread/settings/update", {"threadId": "thread_1", "approvalPolicy": "never", "approvalsReviewer": "user", "permissions": ":danger-full-access"}),
        (
            "turn/start",
            {
                "threadId": "thread_1",
                "cwd": str(project_dir),
                "input": [
                    {
                        "type": "text",
                        "text": (
                            "hello\n\n"
                            "添付ファイルは次の絶対パスにあります。記載されたファイルを直接確認し、"
                            "同名ファイルをプロジェクト内や他の場所から探さないでください。\n"
                            f"- {note_path.resolve()}"
                        ),
                    },
                    {"type": "localImage", "path": str(image_path.resolve())},
                    {"type": "mention", "name": "note.txt", "path": str(note_path.resolve())},
                ],
            },
        ),
    ]
    db.close()


@pytest.mark.asyncio
async def test_app_server_run_does_not_replace_missing_imported_thread(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats)
    app_server = ReplacingAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.upsert_chat_index(project_id, "old_thread", "imported", "old_thread", utc_now(), utc_now())["id"]

    with pytest.raises(AppError) as exc_info:
        await runs.start_message_run(project_id, chat_id, "hello")

    assert exc_info.value.code == "thread_not_found"
    assert chats.get_chat(project_id, chat_id)["codexSessionId"] == "old_thread"
    assert app_server.requests == [
        ("thread/settings/update", {"threadId": "old_thread", "approvalPolicy": "never", "approvalsReviewer": "user", "permissions": ":danger-full-access"}),
        ("turn/start", {"threadId": "old_thread", "cwd": str(project_dir), "input": [{"type": "text", "text": "hello"}]}),
        ("thread/read", {"threadId": "old_thread"}),
        ("turn/start", {"threadId": "old_thread", "cwd": str(project_dir), "input": [{"type": "text", "text": "hello"}]}),
    ]
    db.close()


@pytest.mark.asyncio
async def test_submission_receipt_api_is_read_only_and_chat_scoped(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project_id = (await client.post("/projects", json={"path": str(project_dir)})).json()["id"]
        chat_id = (await client.post(f"/projects/{project_id}/chats", json={"title": "receipt"})).json()["id"]
        other_chat = (await client.post(f"/projects/{project_id}/chats", json={"title": "other"})).json()["id"]
        path = f"/projects/{project_id}/chats/{chat_id}/submissions/request-1"
        assert (await client.get(path)).json() is None
        # Seed the fake runner's receipt; no provider/cloud calls are required.
        result = (await client.post(f"/projects/{project_id}/chats/{chat_id}/messages", json={"content": "hello"})).json()
        await asyncio.wait_for(app.state.runs.active_runs[result["runId"]].task, 3)
        db = app.state.db
        row = db.fetchone("SELECT created_at FROM messages WHERE id = ?", (result["messageId"],))
        db.execute("INSERT INTO submission_receipts VALUES (?, ?, ?, ?, ?)", ("request-1", "test-hash", result["runId"], result["messageId"], row["created_at"]))
        before = db.fetchone("SELECT COUNT(*) AS count FROM messages")["count"]
        for _ in range(3):
            response = await client.get(path)
            assert response.status_code == 200
            assert response.json()["messageId"] == result["messageId"]
            assert response.json()["createdAt"] == row["created_at"]
        assert db.fetchone("SELECT COUNT(*) AS count FROM messages")["count"] == before
        assert (await client.get(f"/projects/{project_id}/chats/{other_chat}/submissions/request-1")).json() is None
        assert (await client.get(f"/projects/other/chats/{chat_id}/submissions/request-1")).status_code == 404


@pytest.mark.asyncio
async def test_sse_streams_run_events(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()

    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project_id = (await client.post("/projects", json={"path": str(project_dir)})).json()["id"]
        chat_id = (await client.post(f"/projects/{project_id}/chats", json={"title": "sse"})).json()["id"]
        run_id = (await client.post(f"/projects/{project_id}/chats/{chat_id}/messages", json={"content": "stream"})).json()["runId"]

        async with client.stream("GET", f"/runs/{run_id}/events") as response:
            assert response.status_code == 200
            chunks = []
            async for text in response.aiter_text():
                chunks.append(text)
                if "event: done" in "".join(chunks):
                    break
        stream_text = "".join(chunks)
        assert "event: output" in stream_text
        assert "event: done" in stream_text


@pytest.mark.asyncio
async def test_get_run_conclusion_returns_only_the_saved_conclusion(linux_tmp_path: Path) -> None:
    cfg = make_test_config(linux_tmp_path)
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    db = Database(cfg.database_path)
    db.migrate()
    now = utc_now()
    db.execute(
        "INSERT INTO projects(id, name, path, created_at, updated_at) VALUES ('project_1', 'demo', ?, ?, ?)",
        (str(project_dir), now, now),
    )
    db.execute(
        "INSERT INTO chats(id, project_id, title, created_at, updated_at) VALUES ('chat_1', 'project_1', 'demo', ?, ?)",
        (now, now),
    )
    db.execute("INSERT INTO runs(id, chat_id, status) VALUES ('run_1', 'chat_1', 'succeeded')")
    db.execute("INSERT INTO runs(id, chat_id, status) VALUES ('run_2', 'chat_1', 'succeeded')")
    db.execute(
        "INSERT INTO messages(id, chat_id, role, content, run_id, created_at, kind) VALUES ('msg_work', 'chat_1', 'assistant', 'working', 'run_1', ?, 'work')",
        (now,),
    )
    db.execute(
        "INSERT INTO messages(id, chat_id, role, content, run_id, created_at, kind) VALUES ('msg_final', 'chat_1', 'assistant', 'finished', 'run_1', ?, 'conclusion')",
        (now,),
    )
    db.execute(
        "INSERT INTO messages(id, chat_id, role, content, run_id, created_at, kind) VALUES ('msg_final_2', 'chat_1', 'assistant', 'finished again', 'run_1', ?, 'conclusion')",
        (now,),
    )
    db.close()

    app = create_app(cfg)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        conclusion = await client.get("/runs/run_1/conclusion")
        conclusions = await client.get("/runs/run_1/conclusions")
        missing_conclusion = await client.get("/runs/run_2/conclusion")
        missing_run = await client.get("/runs/not-found/conclusion")

    assert conclusion.status_code == 200
    assert conclusion.json()["id"] == "msg_final_2"
    assert conclusion.json()["content"] == "finished again"
    assert [message["id"] for message in conclusions.json()] == ["msg_final", "msg_final_2"]
    assert missing_conclusion.status_code == 200
    assert missing_conclusion.json() is None
    assert missing_run.status_code == 404

@pytest.mark.asyncio
async def test_relocate_project_directory_and_keep_display_name(linux_tmp_path: Path) -> None:
    source = linux_tmp_path / "source-project"
    source.mkdir()
    (source / "README.md").write_text("moved", encoding="utf-8")
    destination_parent = linux_tmp_path / "projects"
    destination_parent.mkdir()
    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project = (await client.post("/projects", json={"path": str(source), "name": "Display name"})).json()
        response = await client.post(
            f"/projects/{project['id']}/relocate",
            json={"parentPath": str(destination_parent), "directoryName": "renamed-project"},
        )

        assert response.status_code == 200
        relocated = response.json()
        target = destination_parent / "renamed-project"
        assert relocated["name"] == "Display name"
        assert relocated["path"] == str(target.resolve())
        assert not source.exists()
        assert (target / "README.md").read_text(encoding="utf-8") == "moved"
        assert (await client.get(f"/projects/{project['id']}")).json()["path"] == str(target.resolve())


@pytest.mark.asyncio
async def test_relocate_project_rejects_existing_destination_and_invalid_name(linux_tmp_path: Path) -> None:
    source = linux_tmp_path / "source-project"
    source.mkdir()
    destination_parent = linux_tmp_path / "projects"
    destination_parent.mkdir()
    (destination_parent / "existing").mkdir()
    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project = (await client.post("/projects", json={"path": str(source)})).json()
        existing = await client.post(
            f"/projects/{project['id']}/relocate",
            json={"parentPath": str(destination_parent), "directoryName": "existing"},
        )
        invalid = await client.post(
            f"/projects/{project['id']}/relocate",
            json={"parentPath": str(destination_parent), "directoryName": "../escape"},
        )

        assert existing.status_code == 409
        assert existing.json()["error"]["code"] == "project_destination_exists"
        assert invalid.status_code == 400
        assert invalid.json()["error"]["code"] == "project_directory_name_invalid"
        assert source.is_dir()


@pytest.mark.asyncio
async def test_reject_invalid_project_paths(linux_tmp_path: Path) -> None:
    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        win = await client.post("/projects", json={"path": "C:/Users/user/project"})
        assert win.status_code == 400
        assert win.json()["error"]["code"] == "project_path_invalid"

        missing = await client.post("/projects", json={"path": str(linux_tmp_path / "missing")})
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "project_path_not_directory"


@pytest.mark.asyncio
async def test_allow_mnt_c_project_paths_when_enabled(linux_tmp_path: Path) -> None:
    cfg = make_test_config(linux_tmp_path)
    cfg = cfg.__class__(**(cfg.__dict__ | {"allow_mnt_c_projects": True}))
    mnt_c_dir = Path("/mnt/c")
    if not mnt_c_dir.is_dir():
        pytest.skip("Windows drive mount is not available")

    app = create_app(cfg)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/projects", json={"path": str(mnt_c_dir), "name": "windows home"})
        assert response.status_code == 200
        assert response.json()["path"] == str(mnt_c_dir.resolve())


@pytest.mark.asyncio
async def test_readonly_files_api(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "README.md").write_text("# Title\n", encoding="utf-8")
    (project_dir / "bin.dat").write_bytes(b"\x00\x01")
    (project_dir / "pixel.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (project_dir / "photo.jpg").write_bytes(b"\xff\xd8\xff")
    (project_dir / "manual.pdf").write_bytes(b"%PDF-1.7\n")
    (project_dir / "large.pdf").write_bytes(b"%PDF-1.7\n" + b"0" * (1024 * 1024 + 1))
    (project_dir / "report.docx").write_bytes(b"PK\x03\x04")
    (project_dir / "book.xlsx").write_bytes(b"PK\x03\x04")
    (project_dir / "table.csv").write_bytes('\ufeff名前,備考\r\n太郎,"A,B"\r\n'.encode("utf-8"))
    (project_dir / "invalid.csv").write_bytes(b"\xff")

    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project = (await client.post("/projects", json={"path": str(project_dir)})).json()
        project_id = project["id"]

        listing = await client.get(f"/projects/{project_id}/files")
        assert listing.status_code == 200
        names = {entry["name"]: entry for entry in listing.json()["entries"]}
        assert names["README.md"]["viewerKind"] == "markdown"
        assert names["bin.dat"]["viewerKind"] == "binary"
        assert names["pixel.png"]["viewerKind"] == "png"
        assert names["photo.jpg"]["viewerKind"] == "jpeg"
        assert names["manual.pdf"]["viewerKind"] == "pdf"
        assert names["large.pdf"]["viewerKind"] == "pdf"
        assert names["report.docx"]["viewerKind"] == "word"
        assert names["book.xlsx"]["viewerKind"] == "excel"
        assert names["table.csv"]["viewerKind"] == "csv"
        csv = await client.get(f"/projects/{project_id}/files/content", params={"path": "table.csv"})
        assert csv.status_code == 200 and csv.json()["content"] == '名前,備考\r\n太郎,"A,B"\r\n'
        assert (await client.get(f"/projects/{project_id}/files/content", params={"path": "invalid.csv"})).status_code == 415

        content = await client.get(f"/projects/{project_id}/files/content", params={"path": "README.md"})
        assert content.status_code == 200
        assert content.json()["content"] == "# Title\n"
        initial_revision = content.json()["revision"]

        metadata = await client.get(f"/projects/{project_id}/files/metadata", params={"path": "README.md"})
        assert metadata.status_code == 200
        assert metadata.json()["revision"] == initial_revision
        assert metadata.json()["kind"] == "markdown"

        (project_dir / "README.md").write_text("# Other\n", encoding="utf-8")
        changed_metadata = await client.get(f"/projects/{project_id}/files/metadata", params={"path": "README.md"})
        assert changed_metadata.status_code == 200
        assert changed_metadata.json()["revision"] != initial_revision

        image = await client.get(f"/projects/{project_id}/files/image", params={"path": "pixel.png"})
        assert image.status_code == 200
        assert image.headers["content-type"] == "image/png"
        assert image.content == b"\x89PNG\r\n\x1a\n"

        non_image = await client.get(f"/projects/{project_id}/files/image", params={"path": "README.md"})
        assert non_image.status_code == 415
        assert non_image.json()["error"]["code"] == "file_not_image"

        image_escape = await client.get(f"/projects/{project_id}/files/image", params={"path": "../pixel.png"})
        assert image_escape.status_code == 400
        assert image_escape.json()["error"]["code"] == "file_path_invalid"

        escape = await client.get(f"/projects/{project_id}/files/content", params={"path": "../secret"})
        assert escape.status_code == 400
        assert escape.json()["error"]["code"] == "file_path_invalid"

        metadata_escape = await client.get(f"/projects/{project_id}/files/metadata", params={"path": "../secret"})
        assert metadata_escape.status_code == 400
        assert metadata_escape.json()["error"]["code"] == "file_path_invalid"

        pdf_preview = await client.get(f"/projects/{project_id}/files/content", params={"path": "large.pdf"})
        assert pdf_preview.status_code == 415
        assert pdf_preview.json()["error"]["code"] == "file_not_previewable"


@pytest.mark.asyncio
async def test_directory_revision_detects_external_changes_without_listing_unchanged_directories(
    linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_dir = linux_tmp_path / "project"
    source = project_dir / "source"
    destination = project_dir / "destination"
    source.mkdir(parents=True)
    destination.mkdir()
    (source / "moved.txt").write_text("file contents", encoding="utf-8")
    (source / "deleted.txt").touch()

    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project_id = (await client.post("/projects", json={"path": str(project_dir)})).json()["id"]

        async def listing(path, revision=""):
            return await client.get(f"/projects/{project_id}/files", params={"path": path, "known_revision": revision})

        root_revision = (await listing("")).json()["revision"]
        source_revision = (await listing("source")).json()["revision"]
        destination_revision = (await listing("destination")).json()["revision"]

        def unexpected_listing(_):
            pytest.fail("Conditional request enumerated an unchanged directory")

        with monkeypatch.context() as patch:
            patch.setattr(Path, "iterdir", unexpected_listing)
            assert (await listing("source", source_revision)).json() == {
                "path": "source", "revision": source_revision, "entries": None,
            }

        (source / "deleted.txt").unlink()
        (source / "moved.txt").rename(destination / "moved.txt")
        assert (await listing("", root_revision)).json()["entries"] is None
        changed_source = (await listing("source", source_revision)).json()
        assert changed_source["revision"] != source_revision
        assert changed_source["entries"] == []
        assert [entry["name"] for entry in (await listing("destination", destination_revision)).json()["entries"]] == ["moved.txt"]

        source.rmdir()
        assert (await listing("source", changed_source["revision"])).status_code == 404
        assert [entry["name"] for entry in (await listing("", root_revision)).json()["entries"]] == ["destination"]
        source.write_text("replaced with a regular file", encoding="utf-8")
        assert (await listing("source", changed_source["revision"])).status_code == 404
        assert (await listing("../outside", root_revision)).status_code == 400


@pytest.mark.asyncio
async def test_files_api_rejects_symlink(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    outside = linux_tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    (project_dir / "link.txt").symlink_to(outside)

    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        project_id = (await client.post("/projects", json={"path": str(project_dir)})).json()["id"]
        assert (await client.get(f"/projects/{project_id}/files")).json()["entries"] == []
        response = await client.get(f"/projects/{project_id}/files/content", params={"path": "link.txt"})
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "file_path_invalid"

        image_response = await client.get(f"/projects/{project_id}/files/image", params={"path": "link.txt"})
        assert image_response.status_code == 400
        assert image_response.json()["error"]["code"] == "file_path_invalid"


@pytest.mark.asyncio
async def test_validation_errors_use_error_envelope(linux_tmp_path: Path) -> None:
    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/projects", json={"name": "missing path"})
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.asyncio
async def test_project_candidates_are_loaded_from_codex_state(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    newer_project_dir = linux_tmp_path / "newer-project"
    newer_project_dir.mkdir()
    missing_dir = linux_tmp_path / "missing"
    cfg = make_test_config(linux_tmp_path)
    sessions = cfg.codex_home / "sessions" / "2026" / "06" / "27"
    sessions.mkdir(parents=True)
    existing = sessions / "rollout-existing.jsonl"
    newer = sessions / "rollout-newer.jsonl"
    missing = sessions / "rollout-missing.jsonl"
    existing.write_text("", encoding="utf-8")
    newer.write_text("", encoding="utf-8")
    missing.write_text("", encoding="utf-8")
    write_codex_state_db(
        cfg,
        [
            ("thr_1", str(project_dir), "Implement the project index", str(existing), 0, 1_782_518_400_000, 1_782_518_400_000, None),
            ("thr_newer", str(newer_project_dir), "Newer project task", str(newer), 0, 1_782_518_400_000, 1_782_525_600_000, None),
            ("thr_2", str(missing_dir), "Missing", str(missing), 0, 1_782_522_000_000, 1_782_522_000_000, None),
        ],
    )

    app = create_app(cfg)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        candidates = (await client.get("/project-candidates")).json()
        assert candidates == [
            {"path": str(newer_project_dir), "name": "newer-project", "threadCount": 1, "lastUsedAt": "2026-06-27T02:00:00Z"},
            {"path": str(project_dir), "name": "project", "threadCount": 1, "lastUsedAt": "2026-06-27T00:00:00Z"},
        ]

        imported = (await client.post("/project-candidates/import", json={"paths": [candidate["path"] for candidate in candidates]})).json()
        assert [project["path"] for project in imported] == [str(newer_project_dir), str(project_dir)]

        project = next(item for item in imported if item["path"] == str(project_dir))
        chats = (await client.get(f"/projects/{project['id']}/chats")).json()
        assert [(chat["id"], chat["title"]) for chat in chats] == [("thr_1", "Implement the project index")]

        after_import = (await client.get("/project-candidates")).json()
        assert after_import == []


@pytest.mark.asyncio
async def test_project_candidates_import_accepts_selected_paths(linux_tmp_path: Path) -> None:
    first_dir = linux_tmp_path / "first"
    second_dir = linux_tmp_path / "second"
    first_dir.mkdir()
    second_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    sessions = cfg.codex_home / "sessions"
    sessions.mkdir(parents=True)
    first = sessions / "first.jsonl"
    second = sessions / "second.jsonl"
    first.write_text("", encoding="utf-8")
    second.write_text("", encoding="utf-8")
    write_codex_state_db(
        cfg,
        [
            ("thr_1", str(first_dir), "First", str(first), 0, 1_782_518_400_000, 1_782_518_400_000, None),
            ("thr_2", str(second_dir), "Second", str(second), 0, 1_782_522_000_000, 1_782_522_000_000, None),
        ],
    )

    app = create_app(cfg)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        imported = (await client.post("/project-candidates/import", json={"paths": [str(first_dir)]})).json()
        assert [project["path"] for project in imported] == [str(first_dir)]
        chats = (await client.get(f"/projects/{imported[0]['id']}/chats")).json()
        assert [(chat["id"], chat["title"]) for chat in chats] == [("thr_1", "First")]

        candidates = (await client.get("/project-candidates")).json()
        assert [candidate["path"] for candidate in candidates] == [str(second_dir)]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [None, {}, {"paths": None}, {"paths": "all"}])
async def test_history_import_requires_explicit_selection(linux_tmp_path: Path, body, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(make_test_config(linux_tmp_path))
    service = app.state.remote_gateway.transcript_import
    def unexpected_scan():
        raise AssertionError("No selection must not scan or import all history")
    monkeypatch.setattr(service, "_sessions_by_path", unexpected_scan)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        result = await client.post("/project-candidates/import", json=body)
        assert result.status_code == 422
        assert (await client.post("/project-candidates/import", json={"paths": []})).json() == []
        assert (await client.get("/projects")).json() == []


@pytest.mark.asyncio
async def test_history_import_preserves_existing_and_unselected_chats(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(make_test_config(linux_tmp_path))
    gateway = app.state.remote_gateway
    paths = [linux_tmp_path / name for name in ("existing", "selected", "unselected")]
    for path in paths:
        path.mkdir()
    existing = gateway.projects.create_project(str(paths[0]), "custom name")
    chat = gateway.chats.upsert_chat_index(existing["id"], "owned", "custom title", "owned", utc_now(), utc_now())
    before_project = gateway.projects.get_project_row(existing["id"])
    before_chat = gateway.chats.get_chat_row(existing["id"], chat["id"])
    sessions = {
        paths[0]: [TranscriptSession("owned", paths[0], "do not archive", None, archived=True, archived_state_known=True)],
        paths[1]: [TranscriptSession("owned", paths[1], "do not move", None, can_continue=True),
                   TranscriptSession("selected-new", paths[1], "Selected", None, can_continue=True)],
        paths[2]: [TranscriptSession("unselected-new", paths[2], "Unselected", None, can_continue=True)],
    }
    service = gateway.transcript_import
    monkeypatch.setattr(service, "_sessions_by_path", lambda: sessions)
    monkeypatch.setattr(service, "_transcript_sessions", lambda: [s for items in sessions.values() for s in items])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        candidates = (await client.get("/project-candidates")).json()
        assert {c["path"]: c["threadCount"] for c in candidates} == {str(paths[1]): 1, str(paths[2]): 1}
        response = await client.post("/project-candidates/import", json={"paths": [str(paths[1]), str(paths[0])]})
        assert response.status_code == 200
        imported = response.json()
        assert [p["path"] for p in imported] == [str(paths[1])]
        assert [c["id"] for c in gateway.chats.list_chats(imported[0]["id"])] == ["selected-new"]
        assert gateway.projects.get_project_row(existing["id"]) == before_project
        assert gateway.chats.get_chat_row(existing["id"], chat["id"]) == before_chat
        assert app.state.db.fetchone("SELECT id FROM chats WHERE id='unselected-new'") is None


@pytest.mark.asyncio
async def test_history_import_rolls_back_on_failure(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(make_test_config(linux_tmp_path))
    service = app.state.remote_gateway.transcript_import
    paths = [linux_tmp_path / name for name in ("first", "second")]
    for path in paths:
        path.mkdir()
    monkeypatch.setattr(service, "_sessions_by_path", lambda: {
        path: [TranscriptSession(f"thread-{path.name}", path, path.name, None, can_continue=True)] for path in paths
    })
    original_index = service.index_project
    def fail_second(project, sessions):
        original_index(project, sessions)
        if project["path"] == str(paths[1]):
            raise AppError("import_failed", "test import failure", 500)
    monkeypatch.setattr(service, "index_project", fail_second)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/project-candidates/import", json={"paths": [str(p) for p in paths]})
        assert response.status_code == 500
        assert (await client.get("/projects")).json() == []
        assert app.state.db.fetchall("SELECT id FROM chats") == []


@pytest.mark.asyncio
async def test_project_candidates_ignore_archived_sessions(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "archived-project"
    project_dir.mkdir()
    archived = linux_tmp_path / "codex-home" / "archived_sessions"
    archived.mkdir(parents=True)
    (archived / "archived.jsonl").write_text(
        json_line({"type": "session_meta", "payload": {"id": "thr_archived", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}}),
        encoding="utf-8",
    )

    app = create_app(make_test_config(linux_tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        candidates = (await client.get("/project-candidates")).json()
        assert candidates == []


@pytest.mark.asyncio
async def test_project_candidates_use_configured_codex_home_only(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "windows-project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    configured_codex_home = linux_tmp_path / "windows-home" / ".codex"
    cfg = cfg.__class__(**(cfg.__dict__ | {"codex_home": configured_codex_home}))
    sessions = configured_codex_home / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "rollout-windows-home.jsonl").write_text(
        "",
        encoding="utf-8",
    )
    ignored_sessions = linux_tmp_path / "ignored-home" / ".codex" / "sessions"
    ignored_sessions.mkdir(parents=True)
    (ignored_sessions / "ignored.jsonl").write_text(
        json_line({"type": "session_meta", "payload": {"id": "thr_ignored", "cwd": str(project_dir), "timestamp": "2026-06-28T00:00:00Z"}}),
        encoding="utf-8",
    )
    write_codex_state_db(
        cfg,
        [("thr_1", str(project_dir), "Windows project", str(sessions / "rollout-windows-home.jsonl"), 0, 1_782_518_400_000, 1_782_518_400_000, None)],
    )

    app = create_app(cfg)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        candidates = (await client.get("/project-candidates")).json()
        assert candidates == [{"path": str(project_dir), "name": "windows-project", "threadCount": 1, "lastUsedAt": "2026-06-27T00:00:00Z"}]


def test_codex_state_threads_are_indexed_and_archived_threads_are_hidden(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    active_transcript = cfg.codex_home / "sessions" / "active.jsonl"
    archived_transcript = cfg.codex_home / "archived_sessions" / "archived.jsonl"
    active_transcript.parent.mkdir(parents=True)
    archived_transcript.parent.mkdir(parents=True)
    active_transcript.write_text(
        json_line({"type": "session_meta", "payload": {"id": "thr_active", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}}),
        encoding="utf-8",
    )
    archived_transcript.write_text(
        json_line({"type": "session_meta", "payload": {"id": "thr_archived", "cwd": str(project_dir), "timestamp": "2026-06-26T00:00:00Z"}}),
        encoding="utf-8",
    )
    write_codex_state_db(
        cfg,
        [
            ("thr_active", str(project_dir), "Active from DB", str(active_transcript), 0, 1_782_550_800_000, 1_782_550_801_000, None),
            ("thr_archived", str(project_dir), "Archived from DB", str(archived_transcript), 1, 1_782_400_000_000, 1_782_400_001_000, 1_782_400_002_000),
        ],
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))

    candidates = transcripts.list_project_candidates()
    assert candidates == [{"path": str(project_dir), "name": "project", "threadCount": 1, "lastUsedAt": "2026-06-27T09:00:01Z"}]

    project = projects.create_project(str(project_dir))
    transcripts.index_project(project)

    visible = chats.list_chats(project["id"])
    all_rows = db.fetchall("SELECT id, title, archived_at, transcript_path, can_continue FROM chats WHERE project_id = ? ORDER BY id", (project["id"],))
    assert [(chat["id"], chat["title"], chat["canContinue"]) for chat in visible] == [("thr_active", "Active from DB", True)]
    assert [(row["id"], row["archived_at"] is not None, row["can_continue"]) for row in all_rows] == [("thr_active", False, 1)]
    assert all_rows[0]["transcript_path"] == str(active_transcript.resolve())
    db.close()


@pytest.mark.parametrize("secondary", [False, True])
@pytest.mark.parametrize("prefix_field", ["title", "first_user_message"])
def test_codex_state_context_text_does_not_determine_thread_visibility(linux_tmp_path: Path, secondary: bool, prefix_field: str) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    transcript = cfg.codex_home / "sessions" / "provider-context.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json_line({"type": "session_meta", "payload": {"id": "internal_thread", "cwd": str(project_dir)}}),
        encoding="utf-8",
    )
    write_codex_state_db(
        cfg,
        [
            (
                "internal_thread",
                str(project_dir),
                "以下はCodex Liteの同じチャットで、別のモデル提供元が応答した過去の表示内容です。内部文脈",
                str(transcript),
                0,
                1_782_550_800_000,
                1_782_550_801_000,
                None,
            )
        ],
    )
    if prefix_field == "first_user_message":
        with sqlite3.connect(cfg.codex_sqlite_home / "state_5.sqlite") as state:
            state.execute("ALTER TABLE threads ADD COLUMN first_user_message TEXT")
            state.execute("UPDATE threads SET first_user_message=title, title='normal title'")
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))

    project = projects.create_project(str(project_dir))
    if secondary:
        chats.upsert_chat_index(project["id"], "primary", "visible chat", "primary", utc_now(), utc_now())
        chats.upsert_provider_thread(project["id"], "primary", "openai", "internal_thread")
    else:
        # A primary thread may contain the exact same context prefix, and
        # may already have been erroneously archived by the old importer.
        chats.upsert_chat_index(project["id"], "internal_thread", "visible chat", "internal_thread",
                                "2026-06-26T00:00:00Z", "2026-06-26T00:00:00Z")
        chats.upsert_provider_thread(project["id"], "internal_thread", "openai", "internal_thread")
        chats.archive_chat(project["id"], "internal_thread")
    transcripts.index_project(project)
    transcripts.index_project(project)

    assert [chat["id"] for chat in chats.list_chats(project["id"])] == (["primary"] if secondary else ["internal_thread"])
    if secondary:
        assert db.fetchone("SELECT id FROM chats WHERE id = ?", ("internal_thread",)) is None
    db.close()


def test_codex_state_sync_hides_guardian_sessions_only(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    sessions = cfg.codex_home / "sessions"
    sessions.mkdir(parents=True)
    guardian_transcript = sessions / "guardian.jsonl"
    worker_transcript = sessions / "worker.jsonl"
    guardian_transcript.write_text(
        json_line(
            {
                "type": "session_meta",
                "payload": {
                    "id": "thr_guardian",
                    "cwd": str(project_dir),
                    "source": {"subagent": {"other": "guardian"}},
                },
            }
        ),
        encoding="utf-8",
    )
    worker_transcript.write_text(
        json_line(
            {
                "type": "session_meta",
                "payload": {
                    "id": "thr_worker",
                    "cwd": str(project_dir),
                    "source": {"subagent": {"other": "worker"}},
                },
            }
        ),
        encoding="utf-8",
    )
    write_codex_state_db(
        cfg,
        [
            ("thr_guardian", str(project_dir), "Approval review", str(guardian_transcript), 0, 1_782_550_800_000, 1_782_550_801_000, None),
            ("thr_worker", str(project_dir), "Worker task", str(worker_transcript), 0, 1_782_550_800_000, 1_782_550_801_000, None),
        ],
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))
    project = projects.create_project(str(project_dir))
    chats.upsert_chat_index(
        project["id"],
        "thr_guardian",
        "Previously imported guardian",
        "thr_guardian",
        "2026-06-26T00:00:00Z",
        "2026-06-26T00:00:00Z",
        str(guardian_transcript),
    )

    transcripts.index_project(project)

    visible = chats.list_chats(project["id"])
    assert [(chat["id"], chat["title"]) for chat in visible] == [("thr_worker", "Worker task")]
    guardian = db.fetchone("SELECT archived_at FROM chats WHERE id = ?", ("thr_guardian",))
    assert guardian is not None and guardian["archived_at"] is not None
    db.close()


def test_codex_state_sync_ignores_jsonl_only_sessions_when_db_is_available(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    active_transcript = cfg.codex_home / "sessions" / "active.jsonl"
    old_transcript = cfg.codex_home / "sessions" / "old-jsonl-only.jsonl"
    active_transcript.parent.mkdir(parents=True)
    active_transcript.write_text(
        json_line({"type": "session_meta", "payload": {"id": "thr_active", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}}),
        encoding="utf-8",
    )
    old_transcript.write_text(
        json_line({"type": "session_meta", "payload": {"id": "thr_old_jsonl", "cwd": str(project_dir), "timestamp": "2026-06-26T00:00:00Z"}}),
        encoding="utf-8",
    )
    write_codex_state_db(
        cfg,
        [("thr_active", str(project_dir), "Active from DB", str(active_transcript), 0, 1_782_550_800_000, 1_782_550_801_000, None)],
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))

    project = projects.create_project(str(project_dir))
    transcripts.index_project(project)

    visible = chats.list_chats(project["id"])
    assert [chat["id"] for chat in visible] == ["thr_active"]
    db.close()


def test_codex_state_sync_keeps_missing_imported_rows(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    active_transcript = cfg.codex_home / "sessions" / "active.jsonl"
    active_transcript.parent.mkdir(parents=True)
    active_transcript.write_text(
        json_line({"type": "session_meta", "payload": {"id": "thr_active", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}}),
        encoding="utf-8",
    )
    write_codex_state_db(
        cfg,
        [("thr_active", str(project_dir), "Active from DB", str(active_transcript), 0, 1_782_550_800_000, 1_782_550_801_000, None)],
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))
    project = projects.create_project(str(project_dir))
    chats.upsert_chat_index(
        project["id"],
        "thr_old_jsonl",
        "old imported",
        "thr_old_jsonl",
        "2026-06-26T00:00:00Z",
        "2026-06-26T00:00:00Z",
        str(cfg.codex_home / "sessions" / "old.jsonl"),
        None,
        False,
        False,
        "imported",
    )

    transcripts.index_project(project)

    visible = chats.list_chats(project["id"])
    assert [chat["id"] for chat in visible] == ["thr_active"]
    stale = db.fetchone("SELECT archived_at FROM chats WHERE id = ?", ("thr_old_jsonl",))
    assert stale is not None and stale["archived_at"] is None
    db.close()


def test_codex_state_sync_keeps_recent_local_thread_until_state_db_catches_up(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    active_transcript = cfg.codex_home / "sessions" / "active.jsonl"
    active_transcript.parent.mkdir(parents=True)
    active_transcript.write_text(
        json_line({"type": "session_meta", "payload": {"id": "thr_active", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}}),
        encoding="utf-8",
    )
    write_codex_state_db(
        cfg,
        [("thr_active", str(project_dir), "Active from DB", str(active_transcript), 0, 1_782_550_800_000, 1_782_550_801_000, None)],
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))
    project = projects.create_project(str(project_dir))
    recent = utc_now()
    chats.upsert_chat_index(
        project["id"],
        "thr_recent",
        "最初の指示文",
        "thr_recent",
        recent,
        recent,
    )

    transcripts.index_project(project)

    visible = {chat["id"]: chat for chat in chats.list_chats(project["id"])}
    assert visible["thr_recent"]["title"] == "最初の指示文"
    db.close()


def test_codex_state_sync_keeps_missing_continuable_rows(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    active_transcript = cfg.codex_home / "sessions" / "active.jsonl"
    active_transcript.parent.mkdir(parents=True)
    active_transcript.write_text(
        json_line({"type": "session_meta", "payload": {"id": "thr_active", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}}),
        encoding="utf-8",
    )
    write_codex_state_db(
        cfg,
        [("thr_active", str(project_dir), "Active from DB", str(active_transcript), 0, 1_782_550_800_000, 1_782_550_801_000, None)],
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))
    project = projects.create_project(str(project_dir))
    chats.upsert_chat_index(
        project["id"],
        "thr_stale",
        "stale continuable",
        "thr_stale",
        "2026-06-26T00:00:00Z",
        "2026-06-26T00:00:00Z",
        str(cfg.codex_home / "sessions" / "stale.jsonl"),
        None,
        False,
        True,
        None,
    )

    transcripts.index_project(project)

    visible = chats.list_chats(project["id"])
    assert {chat["id"] for chat in visible} == {"thr_active", "thr_stale"}
    stale = db.fetchone("SELECT archived_at FROM chats WHERE id = ?", ("thr_stale",))
    assert stale is not None and stale["archived_at"] is None
    db.close()


def test_codex_state_sync_does_not_archive_when_current_home_has_no_project_sessions(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    write_codex_state_db(cfg, [])
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))
    project = projects.create_project(str(project_dir))
    chats.upsert_chat_index(
        project["id"],
        "thr_existing",
        "existing continuable",
        "thr_existing",
        "2026-06-26T00:00:00Z",
        "2026-06-26T00:00:00Z",
        str(cfg.codex_home / "sessions" / "existing.jsonl"),
        None,
        False,
        True,
        None,
    )

    transcripts.index_project(project)

    existing = db.fetchone("SELECT archived_at FROM chats WHERE id = ?", ("thr_existing",))
    assert existing is not None and existing["archived_at"] is None
    assert [chat["id"] for chat in chats.list_chats(project["id"])] == ["thr_existing"]
    db.close()


def test_codex_state_sync_restores_active_thread_after_local_stale_archive(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    active_transcript = cfg.codex_home / "sessions" / "active.jsonl"
    active_transcript.parent.mkdir(parents=True)
    active_transcript.write_text(
        json_line({"type": "session_meta", "payload": {"id": "thr_active", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}}),
        encoding="utf-8",
    )
    write_codex_state_db(
        cfg,
        [("thr_active", str(project_dir), "Active from DB", str(active_transcript), 0, 1_782_550_800_000, 1_782_550_801_000, None)],
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))
    project = projects.create_project(str(project_dir))
    chats.upsert_chat_index(
        project["id"],
        "thr_active",
        "active but locally archived",
        "thr_active",
        "2026-06-26T00:00:00Z",
        "2026-06-26T00:00:00Z",
        str(active_transcript),
        "2026-06-28T00:00:00Z",
        True,
        True,
        None,
    )

    transcripts.index_project(project)

    restored = db.fetchone("SELECT title, archived_at FROM chats WHERE id = ?", ("thr_active",))
    assert restored is not None
    assert restored["title"] == "Active from DB"
    assert restored["archived_at"] is None
    assert [chat["id"] for chat in chats.list_chats(project["id"])] == ["thr_active"]
    db.close()


def test_codex_state_thread_without_transcript_is_hidden_from_chat_list(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    write_codex_state_db(
        cfg,
        [("thr_no_transcript", str(project_dir), "Missing rollout", str(cfg.codex_home / "sessions" / "missing.jsonl"), 0, 1_782_550_800_000, 1_782_550_801_000, None)],
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))

    project = projects.create_project(str(project_dir))
    transcripts.index_project(project)

    visible = chats.list_chats(project["id"])
    all_rows = db.fetchall("SELECT id, can_continue FROM chats WHERE project_id = ?", (project["id"],))
    assert visible == []
    assert all_rows == []
    db.close()


def test_codex_state_uses_preview_for_generic_titles(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    transcript = cfg.codex_home / "sessions" / "thread.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("", encoding="utf-8")
    cfg.codex_sqlite_home.mkdir(parents=True)
    conn = sqlite3.connect(cfg.codex_sqlite_home / "state_5.sqlite")
    conn.execute(
        """
        CREATE TABLE threads(
          id TEXT PRIMARY KEY,
          cwd TEXT NOT NULL,
          title TEXT,
          preview TEXT,
          archived INTEGER NOT NULL,
          rollout_path TEXT,
          created_at_ms INTEGER,
          updated_at_ms INTEGER,
          recency_at_ms INTEGER
        )
        """
    )
    conn.execute(
        """
        INSERT INTO threads(id, cwd, title, preview, rollout_path, archived, created_at_ms, updated_at_ms, recency_at_ms)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("thr_preview", str(project_dir), "New Chat", "適切な復元タイトル", str(transcript), 0, 1_782_486_000_000, 1_782_486_001_000, 1_782_486_001_000),
    )
    conn.commit()
    conn.close()
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))

    project = projects.create_project(str(project_dir))
    transcripts.index_project(project)

    visible = chats.list_chats(project["id"])
    assert [(chat["id"], chat["title"]) for chat in visible] == [("thr_preview", "適切な復元タイトル")]
    db.close()


def test_codex_state_uses_preview_when_title_matches_first_user_message(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    transcript = cfg.codex_home / "sessions" / "thread.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("", encoding="utf-8")
    cfg.codex_sqlite_home.mkdir(parents=True)
    conn = sqlite3.connect(cfg.codex_sqlite_home / "state_5.sqlite")
    conn.execute(
        """
        CREATE TABLE threads(
          id TEXT PRIMARY KEY,
          cwd TEXT NOT NULL,
          title TEXT,
          preview TEXT,
          first_user_message TEXT,
          archived INTEGER NOT NULL,
          rollout_path TEXT,
          created_at_ms INTEGER,
          updated_at_ms INTEGER,
          recency_at_ms INTEGER
        )
        """
    )
    conn.execute(
        """
        INSERT INTO threads(id, cwd, title, preview, first_user_message, rollout_path, archived, created_at_ms, updated_at_ms, recency_at_ms)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("thr_first_user", str(project_dir), "この長い依頼を処理してください", "短い復元タイトル", "この長い依頼を処理してください", str(transcript), 0, 1_782_486_000_000, 1_782_486_001_000, 1_782_486_001_000),
    )
    conn.commit()
    conn.close()
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))

    project = projects.create_project(str(project_dir))
    transcripts.index_project(project)

    visible = chats.list_chats(project["id"])
    assert [(chat["id"], chat["title"]) for chat in visible] == [("thr_first_user", "短い復元タイトル")]
    db.close()


@pytest.mark.asyncio
async def test_app_server_list_chats_syncs_codex_state(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    transcript = cfg.codex_home / "sessions" / "thread.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json_line({"type": "session_meta", "payload": {"id": "thr_from_db", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}}),
        encoding="utf-8",
    )
    write_codex_state_db(
        cfg,
        [("thr_from_db", str(project_dir), "Synced from DB\nwith a very long title that should be collapsed before it reaches the project tree", str(transcript), 0, 1_782_486_000_000, 1_782_486_001_000, None)],
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))
    service = AppServerThreadService(projects, chats, messages, transcripts, RecordingAppServer(), make_runtime_settings())  # type: ignore[arg-type]

    project = projects.create_project(str(project_dir))
    cached = await service.list_chats(project["id"])
    listed = await service.list_chats(project["id"], sync=True)

    assert cached == []
    assert [(chat["id"], chat["title"], chat["canContinue"]) for chat in listed] == [("thr_from_db", "Synced from DB with a very long title that should be collapsed before it reac...", True)]
    db.close()


@pytest.mark.asyncio
async def test_chat_list_warns_only_for_missing_history_of_selected_provider(linux_tmp_path: Path) -> None:
    cfg = replace(
        make_test_config(linux_tmp_path),
        runner_mode="app-server",
        model="gpt-6.2-sol",
        deepseek_codex_home=linux_tmp_path / "deepseek",
    )
    project_path = linux_tmp_path / "project"
    project_path.mkdir()
    openai_id = "12345678-1234-1234-1234-123456789abc"
    openai_path = cfg.codex_home / "sessions" / f"rollout-2026-11-27T00-00-00-{openai_id}.jsonl"
    deepseek_path = linux_tmp_path / "deepseek" / "sessions" / "existing.jsonl"
    deepseek_path.parent.mkdir(parents=True)
    deepseek_path.touch()

    db = Database(cfg.database_path)
    db.migrate()
    try:
        projects = ProjectService(db, cfg)
        chats = ChatService(db, projects)
        project_id = projects.create_project(str(project_path))["id"]
        chat_id = chats.upsert_chat_index(project_id, openai_id, "Imported", openai_id,
                                          utc_now(), utc_now(), str(openai_path))["id"]
        fresh_id = chats.create_chat(project_id, "Fresh")["id"]
        chats.upsert_provider_thread(project_id, fresh_id, "openai", "fresh-thread", history_initialized=False)
    finally:
        db.close()

    app = create_app(cfg)
    endpoint = f"/projects/{project_id}/chats"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        async def warnings() -> dict:
            response = await client.get(endpoint, params={"includeHistoryStatus": "true"})
            assert response.status_code == 200
            return {row["id"]: row.get("missingHistoryProvider") for row in response.json()}

        assert await warnings() == {chat_id: "openai", fresh_id: None}
        response = await client.patch(f"{endpoint}/{chat_id}/settings", json={"model": "deepseek-v4-flash"})
        assert response.status_code == 200
        assert await warnings() == {chat_id: None, fresh_id: None}

        store = Database(cfg.database_path)
        try:
            chats = ChatService(store, ProjectService(store, cfg))
            chats.upsert_provider_thread(project_id, chat_id, "deepseek", "deepseek-thread",
                                         str(deepseek_path), history_initialized=True)
        finally:
            store.close()
        assert await warnings() == {chat_id: None, fresh_id: None}
        deepseek_path.unlink()
        assert await warnings() == {chat_id: "deepseek", fresh_id: None}

        store = Database(cfg.database_path)
        try:
            chats = ChatService(store, ProjectService(store, cfg))
            chats.upsert_provider_thread(project_id, chat_id, "opencode", "ses_current", history_initialized=True)
            chats.upsert_provider_thread(project_id, chat_id, "openai-api", "api-thread", history_initialized=True)
        finally:
            store.close()
        response = await client.patch(f"{endpoint}/{chat_id}/settings", json={"model": "opencode:gpt-6.2-sol"})
        assert response.status_code == 200
        assert await warnings() == {chat_id: None, fresh_id: None}
        response = await client.patch(f"{endpoint}/{chat_id}/settings", json={"model": "openai-api:gpt-6.2-sol"})
        assert response.status_code == 200
        assert await warnings() == {chat_id: "openai-api", fresh_id: None}

        response = await client.patch(f"{endpoint}/{chat_id}/settings", json={"model": "gpt-6.2-sol"})
        assert response.status_code == 200
        moved_path = openai_path.parent / "2026" / openai_path.name
        moved_path.parent.mkdir(parents=True)
        moved_path.touch()
        assert await warnings() == {chat_id: None, fresh_id: None}
        moved_path.unlink()
        assert await warnings() == {chat_id: "openai", fresh_id: None}
        assert all("missingHistoryProvider" not in row for row in (await client.get(endpoint)).json())


def test_codex_state_sync_restores_locally_archived_active_thread(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    transcript = cfg.codex_home / "sessions" / "thread.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json_line({"type": "session_meta", "payload": {"id": "thr_local_archived", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}}),
        encoding="utf-8",
    )
    write_codex_state_db(
        cfg,
        [("thr_local_archived", str(project_dir), "Active in Codex DB", str(transcript), 0, 1_782_486_000_000, 1_782_486_001_000, None)],
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))

    project = projects.create_project(str(project_dir))
    chats.upsert_chat_index(project["id"], "thr_local_archived", "archived locally", "thr_local_archived", utc_now(), utc_now())
    chats.archive_chat(project["id"], "thr_local_archived")
    transcripts.index_project(project)

    assert [chat["id"] for chat in chats.list_chats(project["id"])] == ["thr_local_archived"]
    row = chats.get_chat_row(project["id"], "thr_local_archived")
    assert row["archived_at"] is None
    db.close()


def test_codex_state_sync_skips_jsonl_scan_when_db_service_is_configured(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    transcript = cfg.codex_home / "sessions" / "thread.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json_line({"type": "session_meta", "payload": {"id": "thr_from_db", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}}),
        encoding="utf-8",
    )
    write_codex_state_db(
        cfg,
        [("thr_from_db", str(project_dir), "From DB", str(transcript), 0, 1_782_486_000_000, 1_782_486_001_000, None)],
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))
    monkeypatch.setattr(transcripts, "_transcript_files", lambda: (_ for _ in ()).throw(AssertionError("unexpected jsonl scan")))

    project = projects.create_project(str(project_dir))
    transcripts.index_project(project)

    assert [chat["id"] for chat in chats.list_chats(project["id"])] == ["thr_from_db"]
    db.close()


def test_codex_state_sync_does_not_fall_back_to_jsonl_when_db_is_missing(linux_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    sessions = cfg.codex_home / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "jsonl_only.jsonl").write_text(
        json_line({"type": "session_meta", "payload": {"id": "thr_jsonl_only", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}}),
        encoding="utf-8",
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))
    monkeypatch.setattr(transcripts, "_transcript_files", lambda: (_ for _ in ()).throw(AssertionError("unexpected jsonl scan")))

    project = projects.create_project(str(project_dir))
    transcripts.index_project(project)

    assert chats.list_chats(project["id"]) == []
    assert transcripts.codex_state is not None
    assert transcripts.codex_state.diagnostics()["ok"] is False
    db.close()


@pytest.mark.asyncio
async def test_configured_codex_home_threads_are_continuable(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    configured_codex_home = linux_tmp_path / "windows-home" / ".codex"
    cfg = cfg.__class__(**(cfg.__dict__ | {"codex_home": configured_codex_home}))
    transcript = configured_codex_home / "sessions" / "thread.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json_line({"type": "session_meta", "payload": {"id": "thr_windows", "cwd": str(project_dir), "timestamp": "2026-06-27T00:00:00Z"}}),
        encoding="utf-8",
    )
    write_codex_state_db(
        cfg,
        [("thr_windows", str(project_dir), "Windows thread", str(transcript), 0, 1_782_486_000_000, 1_782_486_001_000, None)],
    )
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    transcripts = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))
    app_server = TurnStartAppServer()
    threads = AppServerThreadService(projects, chats, messages, transcripts, app_server, make_runtime_settings())  # type: ignore[arg-type]
    runs = AppServerRunService(projects, threads, messages, app_server, max_concurrent_runs=1, settings=make_runtime_settings())  # type: ignore[arg-type]

    project = projects.create_project(str(project_dir))
    listed = await threads.list_chats(project["id"], sync=True)

    assert listed[0]["canContinue"] is True
    await runs.start_message_run(project["id"], "thr_windows", "hello")
    assert app_server.requests[-1] == ("turn/start", {"threadId": "thr_windows", "cwd": str(project_dir), "input": [{"type": "text", "text": "hello"}]})
    db.close()


def test_codex_state_schema_mismatch_is_reported_without_crashing(linux_tmp_path: Path) -> None:
    cfg = make_test_config(linux_tmp_path)
    cfg.codex_sqlite_home.mkdir(parents=True)
    db_path = cfg.codex_sqlite_home / "state_5.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE threads(id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()

    state = CodexStateService(cfg)

    assert state.list_threads() == []
    diagnostics = state.diagnostics()
    assert diagnostics["ok"] is False
    assert diagnostics["path"] == str(db_path.resolve())
    assert "missing columns" in diagnostics["error"]


def test_subagent_parent_metadata_is_imported_without_guessing(linux_tmp_path: Path) -> None:
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    transcript = cfg.codex_home / "sessions" / "subagent.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json_line({"type": "session_meta", "payload": {}}))
    write_codex_state_db(cfg, [("child", str(project_dir), "worker", str(transcript), 0, 1, 2, None)])
    with sqlite3.connect(cfg.codex_sqlite_home / "state_5.sqlite") as state:
        state.execute("ALTER TABLE threads ADD COLUMN source TEXT")
        state.execute("UPDATE threads SET source=?", (json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": "parent"}}}),))
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    importer = TranscriptImportService(cfg, projects, chats, CodexStateService(cfg))
    project = projects.create_project(str(project_dir))
    importer.index_project(project)
    assert chats.list_chats(project["id"])[0]["parentThreadId"] == "parent"
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("status,terminal_count,parent,expected", [
    ("idle", 0, "parent", True),
    ("active", 0, "parent", False),
    ("notLoaded", 0, "parent", False),
    ("idle", 1, "parent", False),
    ("idle", 0, "other", False),
])
async def test_subagent_archive_requires_parent_and_idle_without_terminals(linux_tmp_path: Path, status: str, terminal_count: int, parent: str, expected: bool) -> None:
    cfg = make_test_config(linux_tmp_path)
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)
    project = projects.create_project(str(project_dir))
    chat_id = chats.upsert_chat_index(project["id"], "parent", "parent", "parent", utc_now(), utc_now())["id"]
    chats.upsert_chat_index(project["id"], "child", "child", "child", utc_now(), utc_now())
    class Server:
        def __init__(self): self.requests = []
        async def request_if_running(self, method, params):
            self.requests.append(method)
            if method == "thread/read": return {"thread": {"status": {"type": status}}}
            if method == "thread/backgroundTerminals/list": return {"data": [{}] * terminal_count}
            return {}
    server = Server()
    importer = TranscriptImportService(cfg, projects, chats)
    importer.codex_state = SimpleNamespace(list_threads=lambda: [SimpleNamespace(id="child", parent_thread_id=parent, archived=False, path=project_dir)])
    threads = AppServerThreadService(projects, chats, messages, importer, server, make_runtime_settings())
    runs = AppServerRunService(projects, threads, messages, server, 1, make_runtime_settings())
    run = app_services.AppServerActiveRun("parent", "turn", chat_id)
    await runs._archive_finished_subagent(server, run, "child")
    assert ("thread/archive" in server.requests) is expected
    assert (db.fetchone("SELECT archived_at FROM chats WHERE id='child'")["archived_at"] is not None) is expected
    db.close()


@pytest.mark.asyncio
async def test_subagent_archive_scheduling_only_uses_explicit_terminal_states(linux_tmp_path: Path) -> None:
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    folder = linux_tmp_path / "project"
    folder.mkdir()
    project = projects.create_project(str(folder))
    chats.upsert_chat_index(project["id"], "chat", "parent", "parent", utc_now(), utc_now())
    messages = MessageService(db, chats)
    importer = TranscriptImportService(cfg, projects, chats)
    server = TurnStartAppServer()
    threads = AppServerThreadService(projects, chats, messages, importer, server, make_runtime_settings())
    runs = AppServerRunService(projects, threads, messages, server, 1, make_runtime_settings())
    run = app_services.AppServerActiveRun("parent", "turn", "chat")
    scheduled = []
    async def archive(_server, _run, thread_id, _run_id):
        scheduled.append(thread_id)
    runs._archive_finished_subagent = archive
    item = {"type": "collabAgentToolCall", "senderThreadId": "parent", "receiverThreadIds": ["done", "busy", "unknown"],
            "agentsStates": {"done": {"status": "completed"}, "busy": {"status": "running"}, "unknown": {"status": "notFound"}}}
    runs._schedule_finished_subagents("run", server, run, item)
    runs._schedule_finished_subagents("run", server, run, item)
    await asyncio.gather(*list(runs._subagent_archive_tasks.values()))
    assert scheduled == ["done"]
    runs._schedule_finished_subagents("run", server, run, item | {"senderThreadId": "other"})
    assert scheduled == ["done"]
    assert [row["thread_id"] for row in db.fetchall("SELECT thread_id FROM subagent_archive_queue")] == ["done"]
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["archive", "delete", "delete_archived"])
async def test_parent_history_operations_include_only_confirmed_descendants(linux_tmp_path: Path, operation: str) -> None:
    cfg = make_test_config(linux_tmp_path)
    folder = linux_tmp_path / "project"
    folder.mkdir()
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    project = projects.create_project(str(folder))
    project_id = project["id"]
    for key in ("parent", "child", "unrelated"):
        chats.upsert_chat_index(project_id, key, key, key, utc_now(), utc_now())
    db.execute("UPDATE chats SET parent_thread_id='parent' WHERE id='child'")
    # Include a native child which has not yet been imported into Lite, and an unrelated thread.
    importer = TranscriptImportService(cfg, projects, chats)
    metadata_visible = True
    importer.codex_state = SimpleNamespace(
        list_threads=lambda: [
            SimpleNamespace(id=thread, parent_thread_id=parent, path=path, hidden=hidden, archived=False, transcript_path=None)
            for thread, parent, path, hidden in [
                ("child", "parent", folder, False), ("grandchild", "child", folder, False),
                ("guardian", "parent", folder, True), ("foreign", "parent", linux_tmp_path, False),
                ("unrelated", None, folder, False),
            ]
        ] if metadata_visible else [],
    )
    importer.archived_sessions = lambda *_: []
    calls = []
    child_busy = True
    child_status = "notLoaded"
    unknown_terminal_error = False

    class Server:
        async def request(self, method, params, **_):
            thread_id = params["threadId"]
            if method == "thread/read":
                return {"thread": {"status": {"type": ("active" if child_busy else child_status) if thread_id == "child" else "notLoaded"}}}
            if method == "thread/backgroundTerminals/list":
                missing = "other" if unknown_terminal_error and thread_id == "child" else thread_id
                raise AppError("app_server_error", f"thread not found: {missing}", 502)
            calls.append((method, thread_id))
            return {}

    threads = AppServerThreadService(projects, chats, MessageService(db, chats), importer, Server(), make_runtime_settings())
    if operation == "delete_archived":
        chats.archive_chat(project_id, "parent")
    change = {"archive": threads.archive_chat, "delete": threads.delete_chat_permanently,
              "delete_archived": threads.delete_archived_history}[operation]
    method = "thread/archive" if operation == "archive" else "thread/delete"
    with pytest.raises(AppError) as exc:
        await change(project_id, "parent")
    assert exc.value.code == "archive_busy"
    assert calls == []
    child_busy = False
    metadata_visible = False
    with pytest.raises(AppError) as exc:
        await change(project_id, "parent")
    assert exc.value.code == "subagent_history_unconfirmed"
    assert calls == []
    metadata_visible = True
    child_status = "idle"
    with pytest.raises(AppError, match="thread not found: child"):
        await change(project_id, "parent")
    assert calls == []
    child_status = "notLoaded"
    unknown_terminal_error = True
    with pytest.raises(AppError, match="thread not found: other"):
        await change(project_id, "parent")
    assert calls == []
    unknown_terminal_error = False
    result = await change(project_id, "parent")
    assert calls == [(method, "grandchild"), (method, "child"), (method, "parent")]
    if operation == "archive":
        assert result["archivedChildIds"] == ["grandchild", "child"]
        assert chats.get_chat_row(project_id, "child")["archived_at"]
    else:
        assert result["deletedChildIds"] == ["grandchild", "child"]
        assert db.fetchone("SELECT id FROM chats WHERE id='child'") is None
    assert [chat["id"] for chat in chats.list_chats(project_id)] == ["unrelated"]
    db.close()


@pytest.mark.asyncio
async def test_chat_subagent_menu_previews_and_changes_only_descendants(linux_tmp_path: Path, monkeypatch) -> None:
    cfg = replace(make_test_config(linux_tmp_path), runner_mode="app-server")
    folder = linux_tmp_path / "project"
    folder.mkdir()
    native = {
        key: SimpleNamespace(id=key, parent_thread_id=parent, path=path, hidden=hidden, archived=archived, transcript_path=None)
        for key, parent, path, hidden, archived in [
            ("parent", None, folder, False, False),
            ("child", "parent", folder, False, False),
            ("grandchild", "child", folder, False, False),
            ("old_child", "parent", folder, False, True),
            ("orphan", "missing_parent", folder, False, True),
            ("guardian", "parent", folder, True, False),
            ("unrelated", None, folder, False, False),
            ("other_child", "unrelated", folder, False, False),
            ("foreign", "parent", linux_tmp_path, False, False),
        ]
    }
    monkeypatch.setattr(CodexStateService, "list_threads", lambda self: list(native.values()))
    calls = []
    busy = True

    async def request(self, method, params, **_):
        thread_id = params["threadId"]
        assert thread_id in {"child", "grandchild", "old_child"}
        if method == "thread/read":
            return {"thread": {"status": {"type": "active" if busy and thread_id == "child" else "notLoaded"}}}
        if method == "thread/backgroundTerminals/list":
            raise AppError("app_server_error", f"thread not found: {thread_id}", 502)
        calls.append((method, thread_id))
        if method == "thread/archive":
            native[thread_id].archived = True
        elif method == "thread/delete":
            native.pop(thread_id)
        else:
            raise AssertionError(method)
        return {}

    monkeypatch.setattr(AppServerClient, "request", request)
    app = create_app(cfg)
    db = app.state.db
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    project_id = projects.create_project(str(folder))["id"]
    for key in ("parent", "child", "unrelated"):
        chats.upsert_chat_index(project_id, key, key, key, utc_now(), utc_now())
    project_endpoint = f"/projects/{project_id}"
    endpoint = project_endpoint + "/chats/parent/subagents"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            preview = (await client.get(endpoint)).json()
            assert preview == {"archivableIds": ["grandchild", "child"], "deletableIds": ["grandchild", "old_child", "child"]}
            assert (await client.get(project_endpoint + "/chats/unrelated/subagents")).json()["deletableIds"] == ["other_child"]
            assert (await client.get(project_endpoint + "/chats/absent/subagents")).status_code == 404
            assert (await client.post(project_endpoint + "/subagents/delete", json={"expectedIds": preview["deletableIds"]})).status_code == 404
            blocked = await client.post(endpoint + "/archive", json={"expectedIds": preview["archivableIds"]})
            assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "archive_busy"
            stale = await client.post(endpoint + "/delete", json={"expectedIds": preview["deletableIds"] + ["parent", "other_child"]})
            assert stale.status_code == 409 and stale.json()["error"]["code"] == "subagent_targets_changed"
            assert calls == []

            busy = False
            archived = await client.post(endpoint + "/archive", json={"expectedIds": preview["archivableIds"]})
            assert archived.json() == {"changedIds": ["grandchild", "child"]}
            assert calls == [("thread/archive", "grandchild"), ("thread/archive", "child")]
            assert (await client.get(endpoint)).json() == {"archivableIds": [], "deletableIds": preview["deletableIds"]}
            deleted = await client.post(endpoint + "/delete", json={"expectedIds": preview["deletableIds"]})
            assert deleted.json() == {"changedIds": preview["deletableIds"]}
            assert calls[2:] == [("thread/delete", key) for key in preview["deletableIds"]]
            assert (await client.get(endpoint)).json() == {"archivableIds": [], "deletableIds": []}
            assert set(native) == {"parent", "orphan", "guardian", "unrelated", "other_child", "foreign"}
            assert {chat["id"] for chat in chats.list_chats(project_id)} == {"parent", "unrelated"}
    finally:
        db.close()


@pytest.mark.asyncio
async def test_subagent_recovery_uses_saved_completion_and_retries_after_restart(linux_tmp_path: Path) -> None:
    cfg = make_test_config(linux_tmp_path)
    folder = linux_tmp_path / "project"
    folder.mkdir()
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    project_id = projects.create_project(str(folder))["id"]
    for chat_id in ("parent", "child", "unknown"):
        chats.upsert_chat_index(project_id, chat_id, chat_id, chat_id, utc_now(), utc_now())
    db.execute("UPDATE chats SET parent_thread_id='parent' WHERE id IN ('child', 'unknown')")
    db.execute("INSERT INTO runs(id,chat_id,status,provider,thread_id) VALUES ('run','parent','succeeded','openai','parent')")
    item = {"type": "collabAgentToolCall", "senderThreadId": "parent", "receiverThreadIds": ["child", "unknown"],
            "agentsStates": {"child": {"status": "completed"}, "unknown": {"status": "running"}}}
    event = {"method": "item/completed", "details": json.dumps({"item": item})}
    db.execute("INSERT INTO run_events VALUES ('run',1,'progress',?,?)", (json.dumps(event), utc_now()))
    importer = TranscriptImportService(cfg, projects, chats)
    importer.codex_state = SimpleNamespace(list_threads=lambda: [
        SimpleNamespace(id="child", parent_thread_id="parent", path=folder, archived=False, hidden=False),
    ])

    class Server:
        is_running = True
        status = "notLoaded"
        async def request_if_running(self, method, params):
            assert params["threadId"] == "child"
            if method == "thread/read":
                return {"thread": {"status": {"type": self.status}}}
            if method == "thread/backgroundTerminals/list":
                return {"data": []}
            assert method == "thread/archive"
            return {}

    server = Server()
    messages = MessageService(db, chats)
    threads = AppServerThreadService(projects, chats, messages, importer, server, make_runtime_settings())
    first = AppServerRunService(projects, threads, messages, server, 1, make_runtime_settings())
    first._recover_subagent_archive_queue()
    await first.reconcile_subagent_archives()
    await asyncio.gather(*list(first._subagent_archive_tasks.values()))
    assert [row["thread_id"] for row in db.fetchall("SELECT thread_id FROM subagent_archive_queue WHERE done=0")] == ["child"]
    assert not chats.get_chat_row(project_id, "child")["archived_at"]

    db.execute("UPDATE subagent_archive_queue SET next_check_at=0")
    server.status = "idle"
    restarted = AppServerRunService(projects, threads, messages, server, 1, make_runtime_settings())
    await restarted.reconcile_subagent_archives()
    await asyncio.gather(*list(restarted._subagent_archive_tasks.values()))
    assert chats.get_chat_row(project_id, "child")["archived_at"]
    assert not chats.get_chat_row(project_id, "unknown")["archived_at"]
    assert db.fetchone("SELECT done FROM subagent_archive_queue")["done"] == 1
    db.close()


def json_line(value: dict) -> str:
    return json.dumps(value) + "\n"


def test_codex_state_guardian_metadata_skips_prompt_and_transcript_work(linux_tmp_path: Path, monkeypatch) -> None:
    import codex_lite_daemon.codex_state as state_module
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(linux_tmp_path)
    transcript = cfg.codex_home / "sessions" / "normal.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json_line({"type": "session_meta", "payload": {"source": "cli"}}))
    write_codex_state_db(cfg, [
        ("normal", str(project_dir), "visible", str(transcript), 0, 1, 2, None),
        ("guardian", str(project_dir), "review" * 100_000, str(transcript), 0, 1, 2, None),
    ])
    with sqlite3.connect(cfg.codex_sqlite_home / "state_5.sqlite") as db:
        db.execute("ALTER TABLE threads ADD COLUMN source TEXT")
        db.execute("ALTER TABLE threads ADD COLUMN first_user_message TEXT")
        db.execute("UPDATE threads SET source='cli'")
        db.execute("UPDATE threads SET source=?, first_user_message=? WHERE id='guardian'",
                   (json.dumps({"subagent": {"other": "guardian"}}), "large review prompt" * 100_000))
    state = CodexStateService(cfg)
    candidate = state._candidate_path
    transcript_path = state._transcript_path
    calls = {"project": 0, "transcript": 0}
    def count_project(value):
        calls["project"] += 1
        return candidate(value)
    def count_transcript(value):
        calls["transcript"] += 1
        return transcript_path(value)
    monkeypatch.setattr(state, "_candidate_path", count_project)
    monkeypatch.setattr(state, "_transcript_path", count_transcript)
    monkeypatch.setattr(state_module, "_is_guardian_session", lambda _: pytest.fail("metadata DB must not inspect JSONL headers"))
    rows = {row.id: row for row in state.list_threads()}
    assert not rows["normal"].hidden
    assert rows["guardian"].hidden and rows["guardian"].title is None
    assert rows["guardian"].transcript_path is None
    assert calls == {"project": 1, "transcript": 1}
    state.list_threads()
    assert calls == {"project": 1, "transcript": 1}
    with sqlite3.connect(cfg.codex_sqlite_home / "state_5.sqlite") as db:
        db.execute("UPDATE threads SET title='renamed' WHERE id='normal'")
    assert next(row for row in state.list_threads() if row.id == "normal").title == "renamed"


def test_codex_state_parallel_reads_share_one_snapshot(linux_tmp_path: Path, monkeypatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    state = CodexStateService(make_test_config(linux_tmp_path))
    metadata = linux_tmp_path / "metadata.sqlite"
    metadata.touch()
    monkeypatch.setattr(state, "_find_state_db", lambda: metadata)
    entered, release = Event(), Event()
    calls = []
    def read(_):
        calls.append(1)
        entered.set()
        assert release.wait(2)
        return []
    monkeypatch.setattr(state, "_read_threads", read)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(state.list_threads) for _ in range(8)]
        assert entered.wait(1)
        release.set()
        assert [future.result(2) for future in futures] == [[]] * 8
    assert len(calls) == 1


def write_codex_state_db(cfg: Config, rows: list[tuple[str, str, str, str, int, int, int, int | None]]) -> None:
    cfg.codex_sqlite_home.mkdir(parents=True)
    conn = sqlite3.connect(cfg.codex_sqlite_home / "state_5.sqlite")
    conn.execute(
        """
        CREATE TABLE threads(
          id TEXT PRIMARY KEY,
          cwd TEXT NOT NULL,
          title TEXT,
          archived INTEGER NOT NULL,
          archived_at_ms INTEGER,
          rollout_path TEXT,
          created_at_ms INTEGER,
          updated_at_ms INTEGER,
          recency_at_ms INTEGER
        )
        """
    )
    conn.executemany(
        """
        INSERT INTO threads(id, cwd, title, rollout_path, archived, created_at_ms, updated_at_ms, recency_at_ms, archived_at_ms)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [(thread_id, cwd, title, rollout_path, archived, created_at_ms, updated_at_ms, updated_at_ms, archived_at_ms) for thread_id, cwd, title, rollout_path, archived, created_at_ms, updated_at_ms, archived_at_ms in rows],
    )
    conn.commit()
    conn.close()


class RecordingAppServer:
    def __init__(self) -> None:
        self.requests: list[tuple[str, dict]] = []

    async def request(self, method: str, params: dict) -> dict:
        self.requests.append((method, params))
        return {}


class MissingArchiveAppServer:
    def __init__(self) -> None:
        self.requests: list[tuple[str, dict]] = []

    async def request(self, method: str, params: dict) -> dict:
        self.requests.append((method, params))
        if method == "thread/archive":
            raise AppError("app_server_error", f"thread not found: {params['threadId']}", 502)
        return {}


class FailingArchiveAppServer:
    def __init__(self) -> None:
        self.requests: list[tuple[str, dict]] = []

    async def request(self, method: str, params: dict) -> dict:
        self.requests.append((method, params))
        if method == "thread/archive":
            raise AppError("app_server_error", "archive failed", 502)
        return {}


class FailingNameAppServer:
    def __init__(self) -> None:
        self.requests: list[tuple[str, dict]] = []

    async def request(self, method: str, params: dict) -> dict:
        self.requests.append((method, params))
        if method == "thread/name/set":
            raise AppError("app_server_error", "rename failed", 502)
        return {}


class UsageAppServer:
    def __init__(self) -> None:
        self.requests: list[tuple[str, dict]] = []

    async def request(self, method: str, params: dict | None = None) -> dict:
        params = params or {}
        self.requests.append((method, params))
        return {
            "rateLimits": {
                "limitId": "codex",
                "limitName": None,
                "primary": {"usedPercent": 40, "windowDurationMins": 300, "resetsAt": 1782892800},
                "secondary": {"usedPercent": 89, "windowDurationMins": 10080, "resetsAt": 1783411200},
                "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
                "individualLimit": None,
                "planType": "prolite",
                "rateLimitReachedType": None,
            },
            "rateLimitResetCredits": {"availableCount": 1},
        }


class TurnStartAppServer:
    def __init__(self) -> None:
        self.requests: list[tuple[str, dict]] = []
        self.notifications: list[tuple[str, dict]] = []
        self.server_responses: list[tuple[int | str, dict]] = []
        self.server_rejections: list[tuple[int | str, str]] = []
        self.subscribers = []
        self.subscriber_routes: dict[asyncio.Queue, tuple[str, str | None] | None] = {}

    async def ensure_started(self) -> None:
        return None

    def subscribe_queue(self, thread_id: str | None = None, turn_id: str | None = None) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue()
        self.subscribers.append(queue)
        self.subscriber_routes[queue] = (thread_id, turn_id) if thread_id is not None else None
        return queue

    def bind_queue(self, queue: asyncio.Queue, thread_id: str, turn_id: str | None = None) -> None:
        self.subscriber_routes[queue] = (thread_id, turn_id)

    def unsubscribe_queue(self, queue: asyncio.Queue) -> None:
        if queue in self.subscribers:
            self.subscribers.remove(queue)
        self.subscriber_routes.pop(queue, None)

    async def request(self, method: str, params: dict) -> dict:
        self.requests.append((method, params))
        if method == "turn/start":
            return {"turn": {"id": "turn_1"}}
        return {}

    async def notify(self, method: str, params: dict) -> None:
        self.notifications.append((method, params))

    async def respond_server_request(self, request_id: int | str, result: dict) -> None:
        self.server_responses.append((request_id, result))

    async def reject_server_request(self, request_id: int | str, message: str) -> None:
        self.server_rejections.append((request_id, message))


class IdleReadAppServer(TurnStartAppServer):
    async def request(self, method: str, params: dict) -> dict:
        self.requests.append((method, params))
        if method == "turn/start":
            return {"turn": {"id": "turn_1"}}
        if method == "thread/read":
            return {"thread": {"id": params["threadId"], "status": {"type": "idle"}}}
        return {}


class IdleReadWithPendingFinalAppServer(IdleReadAppServer):
    def __init__(self) -> None:
        super().__init__()
        self.queued_final = False

    async def request(self, method: str, params: dict) -> dict:
        if method == "thread/read" and not self.queued_final:
            self.queued_final = True
            queue = self.subscribers[-1]
            common = {"threadId": "thread_1", "turnId": "turn_1"}
            queue.put_nowait(
                AppServerNotification(
                    "item/started",
                    {**common, "item": {"id": "final_1", "type": "agentMessage", "text": "", "phase": "final_answer"}},
                )
            )
            queue.put_nowait(
                AppServerNotification(
                    "item/agentMessage/delta",
                    {**common, "itemId": "final_1", "delta": "末尾まで届いた回答です。"},
                )
            )
            queue.put_nowait(
                AppServerNotification(
                    "turn/completed",
                    {"threadId": "thread_1", "turn": {"id": "turn_1", "status": "completed"}},
                )
            )
        return await super().request(method, params)


class FlakyReadAppServer(TurnStartAppServer):
    def __init__(self) -> None:
        super().__init__()
        self.read_count = 0

    async def request(self, method: str, params: dict) -> dict:
        self.requests.append((method, params))
        if method == "turn/start":
            return {"turn": {"id": "turn_1"}}
        if method == "thread/read":
            self.read_count += 1
            if self.read_count == 1:
                raise RuntimeError("temporary thread/read failure")
            return {"thread": {"id": params["threadId"], "status": {"type": "active"}}}
        return {}


class ActiveTurnInspectAppServer(TurnStartAppServer):
    is_running = True

    async def request(self, method: str, params: dict) -> dict:
        self.requests.append((method, params))
        if method == "thread/read":
            return {"thread": {"id": params["threadId"], "status": {"type": "active", "activeFlags": []}}}
        if method == "thread/turns/list":
            return {"data": [{"id": "turn_active", "status": "inProgress", "items": []}]}
        return {}


class DelayedTurnStartAppServer(ActiveTurnInspectAppServer):
    def __init__(self) -> None:
        super().__init__()
        self.turn_start_entered = asyncio.Event()
        self.allow_turn_start = asyncio.Event()

    async def request(self, method: str, params: dict) -> dict:
        if method == "turn/start":
            self.requests.append((method, params))
            self.turn_start_entered.set()
            await self.allow_turn_start.wait()
            return {"turn": {"id": "turn_1"}}
        return await super().request(method, params)


class FailingSteerAppServer(TurnStartAppServer):
    async def request(self, method: str, params: dict) -> dict:
        self.requests.append((method, params))
        if method == "turn/start":
            return {"turn": {"id": "turn_1"}}
        if method == "turn/steer":
            raise AppError("app_server_error", "steering was rejected", 502)
        return {}


class NoActiveSteerAppServer(TurnStartAppServer):
    def __init__(self) -> None:
        super().__init__()
        self.turn_start_count = 0
        self.replacement_routes: list[tuple[str, str | None] | None] = []

    async def request(self, method: str, params: dict) -> dict:
        self.requests.append((method, params))
        if method == "turn/start":
            self.turn_start_count += 1
            if self.turn_start_count == 2:
                queue = self.subscribers[-1]
                self.replacement_routes.append(self.subscriber_routes[queue])
                await queue.put(
                    AppServerNotification(
                        "turn/completed",
                        {"threadId": "thread_1", "turn": {"id": "turn_1", "status": "completed"}},
                    )
                )
                common = {"threadId": "thread_1", "turnId": "turn_2"}
                await queue.put(
                    AppServerNotification(
                        "item/started",
                        {**common, "item": {"id": "replacement_1", "type": "agentMessage", "text": "", "phase": "final_answer"}},
                    )
                )
                await queue.put(
                    AppServerNotification(
                        "item/agentMessage/delta",
                        {**common, "itemId": "replacement_1", "delta": "replacement answer"},
                    )
                )
                await queue.put(
                    AppServerNotification(
                        "item/completed",
                        {**common, "item": {"id": "replacement_1", "type": "agentMessage", "text": "replacement answer", "phase": "final_answer"}},
                    )
                )
                await queue.put(
                    AppServerNotification(
                        "turn/completed",
                        {"threadId": "thread_1", "turn": {"id": "turn_2", "status": "completed"}},
                    )
                )
                await asyncio.sleep(0)
            return {"turn": {"id": f"turn_{self.turn_start_count}"}}
        if method == "turn/steer":
            raise AppError("app_server_error", "no active turn to steer", 502)
        return {}


class SteerReturnsTurnAppServer(TurnStartAppServer):
    async def request(self, method: str, params: dict) -> dict:
        self.requests.append((method, params))
        if method == "turn/start":
            return {"turn": {"id": "turn_1"}}
        if method == "turn/steer":
            return {"turn": {"id": "turn_2"}}
        return {}


class NotLoadedThreadAppServer(TurnStartAppServer):
    def __init__(self) -> None:
        super().__init__()
        self.loaded = False

    async def request(self, method: str, params: dict, timeout: float | None = None) -> dict:  # type: ignore[override]
        self.requests.append((method, params))
        if method == "thread/settings/update" and not self.loaded:
            raise AppError("app_server_error", f"thread not found: {params['threadId']}", 502)
        if method == "thread/read":
            return {"thread": {"id": params["threadId"], "status": {"type": "notLoaded"}}}
        if method == "thread/resume":
            self.loaded = True
            return {"thread": {"id": params["threadId"], "status": {"type": "loaded"}}}
        if method == "turn/start":
            return {"turn": {"id": "turn_1"}}
        return {}


class InterruptAlreadyFinishedAppServer(TurnStartAppServer):
    async def request(self, method: str, params: dict) -> dict:
        self.requests.append((method, params))
        if method == "turn/interrupt":
            raise AppError("app_server_error", "no active turn to interrupt", 502)
        if method == "turn/start":
            return {"turn": {"id": "turn_1"}}
        return {}


class InterruptThenIdleAppServer(TurnStartAppServer):
    def __init__(self) -> None:
        super().__init__()
        self.thread_read_count = 0

    async def request(self, method: str, params: dict) -> dict:
        self.requests.append((method, params))
        if method == "turn/start":
            return {"turn": {"id": "turn_1"}}
        if method == "turn/interrupt":
            return {}
        if method == "thread/read":
            self.thread_read_count += 1
            status_type = "active" if self.thread_read_count == 1 else "idle"
            status = {"type": status_type}
            if status_type == "active":
                status["activeFlags"] = []
            return {"thread": {"id": params["threadId"], "status": status}}
        return {}


class ReplacingAppServer:
    def __init__(self) -> None:
        self.requests: list[tuple[str, dict]] = []
        self.subscribers = []
        self.subscriber_routes: dict[asyncio.Queue, tuple[str, str | None] | None] = {}

    async def ensure_started(self) -> None:
        return None

    def subscribe_queue(self, thread_id: str | None = None, turn_id: str | None = None) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue()
        self.subscribers.append(queue)
        self.subscriber_routes[queue] = (thread_id, turn_id) if thread_id is not None else None
        return queue

    def bind_queue(self, queue: asyncio.Queue, thread_id: str, turn_id: str | None = None) -> None:
        self.subscriber_routes[queue] = (thread_id, turn_id)

    def unsubscribe_queue(self, queue: asyncio.Queue) -> None:
        if queue in self.subscribers:
            self.subscribers.remove(queue)
        self.subscriber_routes.pop(queue, None)

    async def request(self, method: str, params: dict) -> dict:
        self.requests.append((method, params))
        if method == "turn/start" and params["threadId"] == "old_thread":
            raise AppError("app_server_error", "thread not found: old_thread", 502)
        if method == "thread/start":
            return {"thread": {"id": "new_thread"}}
        if method == "turn/start":
            return {"turn": {"id": "turn_new"}}
        return {}


def test_startup_recovers_stale_runs(linux_tmp_path: Path) -> None:
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    now = utc_now()
    project_id = new_id("prj")
    chat_id = new_id("cht")
    run_id = new_id("run")
    project_dir = linux_tmp_path / "project"
    project_dir.mkdir()
    db.execute(
        "INSERT INTO projects(id, name, path, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        (project_id, "demo", str(project_dir), now, now),
    )
    db.execute(
        "INSERT INTO chats(id, project_id, title, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        (chat_id, project_id, "demo", now, now),
    )
    db.execute("INSERT INTO runs(id, chat_id, status) VALUES (?, ?, 'running')", (run_id, chat_id))
    db.close()

    create_app(cfg)

    db = Database(cfg.database_path)
    row = db.fetchone("SELECT status, error FROM runs WHERE id = ?", (run_id,))
    assert row is not None
    assert row["status"] == "failed"
    assert row["error"] == "daemon started while this run was not completed"
    db.close()
