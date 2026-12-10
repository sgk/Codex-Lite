from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from codex_lite_daemon.app_server import AppServerClient, AppServerClientPool, AppServerNotification
from codex_lite_daemon.app_services import AppServerRunService, AppServerThreadService
from codex_lite_daemon.db import Database
from codex_lite_daemon.errors import AppError
from codex_lite_daemon.openai_api import OPENAI_API_PROVIDER, api_home, read_openai_api_key
from codex_lite_daemon.runner.codex_runner import CodexRunner
from codex_lite_daemon.services import ChatService, MessageService, ProjectService
from codex_lite_daemon.transcript_import import TranscriptImportService, _transcript_message
from test_api import TurnStartAppServer, make_runtime_settings, make_test_config


@pytest.fixture
def key_file(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    path = tmp_path / ".config/codex-lite/openai.env"
    path.parent.mkdir(parents=True)
    return path


def test_key_only_from_private_explicit_file(key_file, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-environment-fixture")
    assert read_openai_api_key() is None
    key_file.write_text("OPENAI_API_KEY=sk-unit-test\n", encoding="utf-8")
    key_file.chmod(0o644)
    assert read_openai_api_key() is None
    key_file.chmod(0o600)
    assert read_openai_api_key() == "sk-unit-test"


async def test_openai_api_never_starts_without_key(key_file, tmp_path):
    cfg = make_test_config(tmp_path)
    pool = AppServerClientPool(cfg, CodexRunner(cfg))
    client = pool.client_for_provider(OPENAI_API_PROVIDER)
    with pytest.raises(AppError) as caught:
        await client.prepare()
    assert caught.value.code == "openai_api_key_missing"
    assert not any(entry["running"] for entry in pool.diagnostics().values())
    assert not api_home(cfg.app_data_dir).exists()


def test_paginated_transcript_takes_user_text_from_completed_user_items_only():
    record = {"type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "UserMessage", "id": "real-user-message", "content": [{"type": "text", "text": "以前の指示\n次の行"}],
    }}}
    message = _transcript_message("chat", record, 1)
    assert message["id"] == "real-user-message"
    assert message["content"] == "以前の指示\n次の行"
    assert _transcript_message("chat", {"type": "response_item", "payload": {
        "type": "message", "role": "user", "content": [{"type": "input_text", "text": "app-server supplied context"}],
    }}, 1) is None


@pytest.mark.parametrize("api_provider", ["openai-api", "opencode"])
async def test_api_send_keeps_the_model_selected_when_queued_and_same_visible_chat(tmp_path, monkeypatch, api_provider):
    monkeypatch.setattr("codex_lite_daemon.app_services.read_openai_api_key", lambda: "sk-unit-test")
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    cfg = make_test_config(tmp_path)
    db = Database(cfg.database_path)
    db.migrate()
    projects = ProjectService(db, cfg)
    chats = ChatService(db, projects)
    messages = MessageService(db, chats)

    class Server(TurnStartAppServer):
        def __init__(self, thread_id):
            super().__init__()
            self.thread_id = thread_id

        async def request(self, method, params):
            if method == "thread/start":
                self.requests.append((method, params))
                return {"thread": {"id": self.thread_id}}
            if method == "turn/steer":
                self.requests.append((method, params))
                raise AppError("opencode_transport", "OpenCode reply was lost", 502)
            if method == "opencode/steer-receipt":
                self.requests.append((method, params))
                steer = next(p for name, p in self.requests if name == "turn/steer")
                assert params["messageId"] == steer["messageId"]
                return {"accepted": True}
            return await super().request(method, params)

    api_model = f"{api_provider}:gpt-5-codex"
    servers = {"openai": Server("original-thread"), api_provider: Server("api-thread")}

    class Pool:
        def client_for_provider(self, provider):
            return servers[provider]

    settings = make_runtime_settings(model="gpt-5-codex")
    threads = AppServerThreadService(projects, chats, messages, TranscriptImportService(cfg, projects, chats), Pool(), settings)
    runs = AppServerRunService(projects, threads, messages, Pool(), max_concurrent_runs=2, settings=settings, db=db)
    project_id = projects.create_project(str(project_dir))["id"]
    chat_id = chats.create_chat(project_id, "same visible chat")["id"]
    async def finish(server, thread_id, text):
        common = {"threadId": thread_id, "turnId": "turn_1"}
        queue = server.subscribers[-1]
        queue.put_nowait(AppServerNotification("item/completed", {**common, "item": {
            "id": "answer", "type": "agentMessage", "phase": "final_answer", "text": text,
        }}))
        queue.put_nowait(AppServerNotification("turn/completed", {**common, "turn": {"id": "turn_1", "status": "completed"}}))
        await asyncio.wait_for(asyncio.gather(*runs._watcher_tasks), 3)

    chats.upsert_provider_thread(project_id, chat_id, "openai", "original-thread", history_initialized=True)
    messages.insert_message(chat_id, "user", "元の指示\n二行目", kind="instruction")
    messages.insert_message(chat_id, "assistant", "  途中の情報。\n", kind="work")
    messages.insert_message(chat_id, "tool", "非表示情報", kind="activity")
    try:
        accepted = await runs.submit_message(project_id, chat_id, "次の指示", request_id="pending", requested_model=api_model)
        assert runs.get_run(accepted["runId"])["provider"] == api_provider
        chats.update_chat_settings(project_id, chat_id, {"model": "gpt-5-codex"})
        await runs._submission_tasks[accepted["runId"]]
        assert not servers["openai"].requests
        api_calls = servers[api_provider].requests
        if api_provider == "opencode":
            assert any(method == "thread/settings/update" and params["model"] == "gpt-5-codex" for method, params in api_calls)
        else:
            assert any(method == "thread/start" and params["model"] == "gpt-5-codex" for method, params in api_calls)
        sent = next(params for method, params in api_calls if method == "turn/start")
        assert sent["threadId"] == "api-thread"
        inp = sent["input"][0]["text"]
        assert '元の指示\\n二行目' in inp and '  途中の情報。\\n' in inp
        assert inp.count("次の指示") == 1 and "非表示情報" not in inp
        assert chats.get_provider_thread(project_id, chat_id, api_provider)["thread_id"] == "api-thread"
        assert chats.get_provider_thread(project_id, chat_id, "openai")["thread_id"] == "original-thread"
        assert chats.get_chat(project_id, chat_id)["title"] == "same visible chat"
        with pytest.raises(AppError, match="different content"):
            await runs.submit_message(project_id, chat_id, "次の指示", request_id="pending", requested_model="gpt-5-codex")
        if api_provider == "opencode":
            with pytest.raises(AppError, match="reply was lost"):
                await runs.submit_followup(accepted["runId"], "追加", request_id="steer-1")
        await finish(servers[api_provider], "api-thread", "API側の回答")
        if api_provider == "opencode":
            recovered = await runs.submit_followup(accepted["runId"], "追加", request_id="steer-1")
            assert recovered["runId"] == accepted["runId"]
            assert recovered["messageId"] == (await runs.submit_followup(accepted["runId"], "追加", request_id="steer-1"))["messageId"]
            assert sum(method == "turn/steer" for method, _ in api_calls) == 1
            assert sum(method == "turn/start" for method, _ in api_calls) == 1
        returned = await runs.submit_message(project_id, chat_id, "サブスクに戻す", requested_model="gpt-5-codex")
        await runs._submission_tasks[returned["runId"]]
        sent = next(params for method, params in servers["openai"].requests if method == "turn/start")
        assert sent["threadId"] == "original-thread"
        assert "API側の回答" in sent["input"][0]["text"]
        assert runs.get_run(returned["runId"])["provider"] == "openai"
        assert db.fetchone("SELECT accepted_model FROM runs WHERE id = ?", (accepted["runId"],))["accepted_model"] == api_model
        await finish(servers["openai"], "original-thread", "サブスク側の回答")
    finally:
        await runs.close_submissions()
        await runs.close_watchers()
        await runs.flush_events()
        db.close()


@pytest.mark.skipif(not os.environ.get("CODEX_LITE_OFFLINE_TEST_BIN"), reason="opt-in with an isolated network namespace")
async def test_installed_codex_authenticates_ephemerally_without_network(key_file, tmp_path):
    # Never send the synthetic key to a real endpoint.
    assert {line.split(":", 1)[0].strip() for line in Path("/proc/self/net/dev").read_text().splitlines()[2:]} == {"lo"}
    key_file.write_text("OPENAI_API_KEY=sk-offline-codex-lite-test\n", encoding="utf-8")
    key_file.chmod(0o600)
    config = make_test_config(tmp_path)
    runner = CodexRunner(config)
    runner.codex_path = os.environ["CODEX_LITE_OFFLINE_TEST_BIN"]
    client = AppServerClient(config, runner, OPENAI_API_PROVIDER)
    try:
        await client.prepare()
        account = await client.request("account/read", {"refreshToken": False})
        assert account["account"]["type"] == "apiKey"
        assert read_openai_api_key() not in client._last_env.values()
        assert not (api_home(config.app_data_dir) / "auth.json").exists()
        assert not config.codex_home.exists()
    finally:
        await client.close()
