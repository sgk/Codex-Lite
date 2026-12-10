import asyncio
import json
import os
import socket
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from codex_lite_daemon.app_server import SERVER_REQUEST_ID_KEY
from codex_lite_daemon.deepseek import model_provider_for_model
from codex_lite_daemon.errors import AppError
from codex_lite_daemon.main import create_app
from codex_lite_daemon.opencode import OpenCodeClient, _approval_save_patterns, _permissions, _process_env
from test_api import make_test_config


@pytest.fixture
def ssh_agent_socket(tmp_path, monkeypatch):
    path = tmp_path / "agent.sock"
    with socket.socket(socket.AF_UNIX) as agent:
        agent.bind(str(path))
        agent.listen()
        monkeypatch.setattr("codex_lite_daemon.process_env._LOGIN_ENV", {
            "SSH_AUTH_SOCK": str(path), "SSH_AGENT_PID": "42",
        })
        yield path


def test_opencode_forwards_ssh_socket(tmp_path, monkeypatch):
    ssh_agent_socket = tmp_path / "agent.sock"
    monkeypatch.setattr(Path, "is_socket", lambda path: path == ssh_agent_socket)
    monkeypatch.setattr("codex_lite_daemon.process_env._LOGIN_ENV", {
        "SSH_AUTH_SOCK": str(ssh_agent_socket), "SSH_AGENT_PID": "42",
    })
    monkeypatch.setenv("SSH_AUTH_SOCK", "/not-the-login-shell/agent.sock")
    monkeypatch.setenv("SSH_AGENT_PID", "43")
    monkeypatch.setenv("GIT_SSH_COMMAND", "not-forwarded")
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-not-forwarded")

    env = _process_env("/usr/bin/opencode")
    assert env["SSH_AUTH_SOCK"] == str(ssh_agent_socket)
    assert {"SSH_AGENT_PID", "GIT_SSH_COMMAND", "OPENAI_API_KEY"}.isdisjoint(env)


@pytest.mark.parametrize("value", [None, "relative.sock", "regular-file", "missing.sock"])
def test_opencode_skips_unusable_ssh_socket(tmp_path, monkeypatch, value):
    (tmp_path / "regular-file").touch()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SSH_AUTH_SOCK", str(tmp_path / "parent.sock"))
    is_socket = Path.is_socket
    monkeypatch.setattr(Path, "is_socket", lambda path: path.name in {"relative.sock", "parent.sock"} or is_socket(path))
    login_env = {}
    if value is not None:
        login_env["SSH_AUTH_SOCK"] = value if value == "relative.sock" else str(tmp_path / value)
    monkeypatch.setattr("codex_lite_daemon.process_env._LOGIN_ENV", login_env)

    assert "SSH_AUTH_SOCK" not in _process_env("/usr/bin/opencode")


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["once", "always", "moved", "stop"])
async def test_opencode_routes_approval_or_stops_while_waiting(tmp_path, monkeypatch, outcome):
    stop = outcome == "stop"
    client = OpenCodeClient(tmp_path)
    session = "ses_first"
    calls = []
    finished = asyncio.Event()
    directory = str(tmp_path)
    original_sleep = asyncio.sleep

    async def transport(request):
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, path, body))
        if path == "/api/integration":
            return httpx.Response(200, json={"data": [{"id": "openai", "connections": [{"type": "credential", "method": "key"}]}]})
        if path == "/api/location":
            assert request.url.params["location[directory]"] == str(tmp_path)
            return httpx.Response(200, json={"project": {"id": "project", "directory": str(tmp_path), "canonical": str(tmp_path)}})
        if path == "/api/session/active":
            return httpx.Response(200, json={"data": {session: {"type": "running"}} if not finished.is_set() and any(p.endswith("/prompt") for _, p, _ in calls) else {}})
        if path == "/api/session/" + session:
            assert str(tmp_path) == str(tmp_path.resolve())
            return httpx.Response(200, json={"data": {"location": {"directory": directory}, "model": {"providerID": "openai"}, "outcome": "interrupted" if stop else "succeeded", "time": {"idle": 30}}})
        if path.endswith("/prompt"):
            if body == {"text": "確認"}:
                return httpx.Response(200, json={"data": {"id": "msg_current", "time": {"created": 10}}})
            assert body == {"text": "追加", "id": "msg_next", "delivery": "steer"}
            return httpx.Response(200, json={"data": {"id": "msg_next", "time": {"created": 20}}})
        if path.endswith("/permission"):
            return httpx.Response(200, json={"data": [{"id": "per_once", "action": "shell", "resources": ["git status"], "save": ["git status *"]}]})
        if path.endswith("/reply"):
            assert body == {"decision": "always" if outcome == "always" else "once"}
            finished.set()
            return httpx.Response(204)
        if path.endswith("/interrupt"):
            assert request.url.params["resume"] == "false"
            finished.set()
            return httpx.Response(200, json={"data": {"interrupted": True}})
        if path.endswith("/inbox"):
            return httpx.Response(200, json={"data": []})
        if path.endswith("/message"):
            rows = [{"id": "msg_current", "type": "user"}, {"id": "msg_prior", "type": "assistant"}]
            if finished.is_set() and not stop:
                rows.insert(0, {"id": "msg_next", "type": "user"})
                rows.insert(0, {"id": "msg_tool_only", "type": "assistant", "time": {"completed": 22}, "tokens": {}, "cost": 0.1})
                rows.insert(0, {"id": "msg_reply", "type": "assistant", "time": {"completed": 25}, "tokens": {}, "cost": 0.2, "content": [
                    {"type": "reasoning", "text": "非表示"}, {"type": "text", "text": "確認しました"},
                ]})
            return httpx.Response(200, json={"data": rows})
        raise AssertionError(path)

    async def no_delay(_):
        await original_sleep(0)

    monkeypatch.setattr("codex_lite_daemon.opencode.asyncio.sleep", no_delay)
    async with httpx.AsyncClient(base_url="http://127.0.0.1", transport=httpx.MockTransport(transport)) as http:
        client._http = http
        queue = client.subscribe_queue(session)
        other = client.subscribe_queue("ses_other")
        response = await client.request_if_running("turn/start", {"threadId": session, "cwd": str(tmp_path), "input": [{"type": "text", "text": "確認"}]})
        assert await client.request_if_running("turn/interrupt", {"threadId": session, "turnId": "msg_prior"}) == {}
        client.bind_queue(queue, session, response["turn"]["id"])
        approval = await asyncio.wait_for(queue.get(), 2)
        assert approval.params[SERVER_REQUEST_ID_KEY] == "per_once"
        assert approval.params["command"] == "git status"
        assert approval.params["savePatterns"] == ["git status *"]
        assert "acceptAlways" in approval.params["availableDecisions"]
        if stop:
            await client.request_if_running("turn/interrupt", {"threadId": session, "turnId": "msg_current"})
            assert (await asyncio.wait_for(queue.get(), 2)).params["turn"]["status"] == "interrupted"
            assert not any(path.endswith("/reply") for _, path, _ in calls)
            assert other.empty()
            return
        with pytest.raises(AppError, match="使えない判断"):
            await client.respond_server_request("per_once", {"decision": "acceptForSession"})
        if outcome == "moved":
            directory = str(tmp_path / "other")
            with pytest.raises(AppError) as denied:
                await client.respond_server_request("per_once", {"decision": "acceptAlways"})
            assert denied.value.code == "approval_project_changed"
            assert not any(path.endswith("/reply") for _, path, _ in calls)
        assert await client.request_if_running("turn/steer", {
            "threadId": session, "expectedTurnId": "msg_current", "messageId": "msg_next", "input": [{"type": "text", "text": "追加"}],
        }) == response
        await client.respond_server_request("per_once", {"decision": "acceptAlways" if outcome == "always" else "accept"})
        reply = await asyncio.wait_for(queue.get(), 2)
        assert reply.params["item"]["text"] == "確認しました"
        usage = await asyncio.wait_for(queue.get(), 2)
        assert usage.method == "opencode/usage"
        assert [item["id"] for item in usage.params["samples"]] == ["msg_tool_only", "msg_reply"]
        assert (await asyncio.wait_for(queue.get(), 2)).params["turn"]["status"] == "completed"
        assert other.empty()
        assert sum(path.endswith("/prompt") for _, path, _ in calls) == 2
    assert model_provider_for_model("opencode:gpt-test") == "opencode"


def test_opencode_native_mode_defers_to_configured_rules_and_keeps_lite_denials():
    manual = _permissions(":workspace")
    native = _permissions(":workspace", native=True)
    assert manual == [{"action": "*", "resource": "*", "effect": "ask"}] + native
    assert {"action": "external_directory", "resource": "*", "effect": "deny"} in native
    assert {"action": "subagent", "resource": "*", "effect": "deny"} in native
    assert not _approval_save_patterns("shell", ["git status *", "**"])
    assert not _approval_save_patterns("read", [".env"])
    assert _approval_save_patterns("shell", ["git status *"]) == ("git status *",)


@pytest.mark.asyncio
async def test_opencode_never_uses_oauth_as_api_key(tmp_path):
    client = OpenCodeClient(tmp_path)
    async with httpx.AsyncClient(base_url="http://127.0.0.1", transport=httpx.MockTransport(lambda _:
        httpx.Response(200, json={"data": [{"id": "openai", "connections": [{"type": "credential", "method": "oauth"}]}]})
    )) as http:
        client._http = http
        with pytest.raises(AppError) as err:
            await client._require_key()
        assert err.value.code == "opencode_api_key_required"


@pytest.mark.asyncio
async def test_opencode_waits_for_location_catalog_not_authentication(tmp_path):
    client = OpenCodeClient(tmp_path)
    requests = []

    def transport(request):
        assert request.method == "GET" and request.url.path == "/api/integration"
        assert request.url.params["location[directory]"] == str(tmp_path)
        requests.append(request)
        return httpx.Response(200, json={"data": [] if len(requests) == 1 else [{"id": "openai", "connections": []}]})

    async with httpx.AsyncClient(base_url="http://127.0.0.1", transport=httpx.MockTransport(transport)) as http:
        client._http = http
        with pytest.raises(AppError) as err:
            await client._require_key(str(tmp_path))
        assert err.value.code == "opencode_api_key_required"
        assert len(requests) == 2


@pytest.mark.parametrize("native_status", ["active", "completed", "incomplete"])
async def test_opencode_restart_only_submits_an_unfinished_run(tmp_path, monkeypatch, native_status):
    app = create_app(replace(make_test_config(tmp_path), runner_mode="app-server"))
    gateway = app.state.remote_gateway
    project = gateway.projects.create_project(str(tmp_path))
    chat = gateway.chats.create_chat(project["id"], "restart", {"model": "gpt-5-codex"})
    db = app.state.db
    db.execute("""INSERT INTO runs(id, chat_id, status, provider, accepted_model, thread_id, turn_id)
        VALUES ('old', ?, 'running', 'opencode', 'opencode:gpt-test', 'ses_old', 'msg_old')""", (chat["id"],))
    gateway.chats.db.execute("""INSERT INTO messages(id, chat_id, role, content, run_id, created_at, kind)
        VALUES ('u', ?, 'user', 'work', 'old', '2026-12-10T00:00:00.123Z', 'instruction')""", (chat["id"],))
    monkeypatch.setattr(gateway.app_runs, "list_active_runs", lambda: [{"id": "old", "chatId": chat["id"], "status": "running"}])
    checks = []
    submissions = []

    async def check(method, params):
        checks.append((method, params))
        return {"status": native_status}

    async def start(project_id, chat_id, content, attachments, project_row, chat_row, run_id, message, settings, *_):
        submissions.append((project_id, chat_id, content, settings.model))

    monkeypatch.setattr(app.state.app_server.client_for_provider("opencode"), "request", check)
    monkeypatch.setattr(gateway.app_runs, "_start_message_run_reserved", start)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            assert (await http.post("/runs/prepare-app-restart")).json() == {"markedCount": 1}
            db.execute("UPDATE runs SET status = 'failed', terminal_reason = 'daemon_restarted' WHERE id = 'old'")
            monkeypatch.setattr(gateway.app_runs, "list_active_runs", lambda: [])
            resumed = (await http.post("/runs/resume-after-app-restart")).json()
            assert checks == [("opencode/restart-status", {"threadId": "ses_old", "turnId": "msg_old", "acceptedAtMs": 1796860800123.0})]
            await asyncio.gather(*gateway.app_runs._submission_tasks.values())
            repeated = (await http.post("/runs/resume-after-app-restart")).json()
            assert repeated["resumed"] == []
            if native_status == "incomplete":
                assert len(resumed["resumed"]) == 1
                assert submissions == [(project["id"], chat["id"], "つづけて", "opencode:gpt-test")]
                assert db.fetchone("SELECT request_id FROM submission_receipts")["request_id"] == "resume:old"
            else:
                assert not resumed["resumed"] and not submissions
                assert repeated["pendingCount"] == int(native_status == "active")
    finally:
        await gateway.app_runs.close_submissions()
        await gateway.app_runs.flush_events()
        db.close()


async def test_opencode_automation_uses_the_chat_model(tmp_path, monkeypatch):
    app = create_app(replace(make_test_config(tmp_path), runner_mode="app-server"))
    gateway = app.state.remote_gateway
    project = gateway.projects.create_project(str(tmp_path))
    chat = gateway.chats.create_chat(project["id"], "daily", {"model": "opencode:gpt-test"})
    calls = []

    async def submit(project_id, chat_id, content, *, requested_model):
        calls.append((project_id, chat_id, content, requested_model))
        return {"runId": "run_auto"}

    monkeypatch.setattr(gateway.app_runs, "submit_message", submit)
    path = f"/projects/{project['id']}/chats/{chat['id']}/automations"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            automation = (await http.post(path, json={"name": "check", "prompt": "status", "interval_minutes": 5, "enabled": True})).json()
            result = await http.post(f"{path}/{automation['id']}/run")
            assert result.status_code == 200
            assert result.json()["run"]["runId"] == "run_auto"
        assert calls == [(project["id"], chat["id"], "status", "opencode:gpt-test")]
    finally:
        app.state.db.close()


async def test_project_usage_status_does_not_send_a_model_request(tmp_path, monkeypatch):
    app = create_app(replace(make_test_config(tmp_path), runner_mode="app-server"))
    gateway = app.state.remote_gateway
    project = gateway.projects.create_project(str(tmp_path))
    calls = []
    monkeypatch.setattr("codex_lite_daemon.main.opencode_executable", lambda: "/usr/bin/opencode")

    async def status(method, params):
        calls.append((method, params))
        if len(calls) == 1:
            raise AppError("opencode_transport", "Local status unavailable", 502)
        return {"apiKeyConfigured": True}

    monkeypatch.setattr(app.state.app_server.client_for_provider("opencode"), "request", status)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            url = f"/projects/{project['id']}/usage/opencode"
            unavailable = (await http.get(url)).json()
            configured = (await http.get(url)).json()
            assert unavailable["apiKeyConfigured"] is None and len(unavailable["days"]) == 14
            assert unavailable["days"] == configured["days"]
            assert configured["apiKeyConfigured"] is True
            assert calls == [("opencode/usage-status", {"cwd": str(tmp_path)})] * 2
            assert (await http.get("/projects/missing/usage/opencode")).status_code == 404
    finally:
        app.state.db.close()


@pytest.mark.asyncio
async def test_opencode_v2_offline(tmp_path, monkeypatch, request):
    binary = os.environ.get("CODEX_LITE_OFFLINE_OPENCODE_BIN")
    if not binary:
        pytest.skip("requires OpenCode v2 in an isolated network namespace")
    with open("/proc/self/net/dev", encoding="utf-8") as interfaces:
        assert [line.split(":")[0].strip() for line in interfaces if ":" in line] == ["lo"]
    request.getfixturevalue("ssh_agent_socket")
    for key in ("DATA", "CONFIG", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{key}_HOME", str(tmp_path / key))
    config_dir = tmp_path / "CONFIG" / "opencode"
    config_dir.mkdir(parents=True)
    (config_dir / "opencode.json").write_text(json.dumps({"permissions": [{"action": "shell", "resource": "git push *", "effect": "deny"}]}))
    monkeypatch.setattr("codex_lite_daemon.opencode.executable", lambda: binary)
    project = tmp_path / "project"
    project.mkdir()
    client = OpenCodeClient(tmp_path / "service")
    try:
        await client.ensure_started()
        with pytest.raises(AppError, match="APIキー"):
            await client._require_key()
        await client._call("POST", "/api/credential", {
            "integrationID": "openai", "activate": True, "value": {"type": "key", "key": "sk-dummy-only"},
        })
        async with asyncio.timeout(5):
            for params in ({}, {"location[directory]": str(project)}):
                while not any(i["id"] == "openai" and i["connections"] for i in (await client._call("GET", "/api/integration", params=params))["data"]):
                    await asyncio.sleep(0.1)
        await client._require_key()
        catalog = await client.request("model/list")
        model = next(item["id"] for item in catalog["data"] if item["id"].startswith("gpt-"))
        created = await client.request("thread/start", {"cwd": str(project)})
        sid = created["thread"]["id"]
        await client.request("thread/settings/update", {"threadId": sid, "model": model, "permissions": ":workspace"})
        await client.request("thread/name/set", {"threadId": sid, "name": "Example"})
        actual = (await client._call("GET", "/api/session/" + sid))["data"]
        assert actual["model"]["id"].removeprefix("openai/") == model
        assert actual["location"]["directory"] == str(project)
        assert actual["title"] == "Example"
        assert any(rule["action"] == "external_directory" and rule["effect"] == "deny" for rule in actual["permissions"])
        permission_path = f"/api/session/{sid}/permission"
        async def effect(action, resource):
            return (await client._call("POST", permission_path, {"action": action, "resources": [resource]}))["data"]["effect"]
        assert await client._can_save_project_approval(str(project))
        request = (await client._call("POST", permission_path, {
            "action": "shell", "resources": ["git status -sb"], "save": ["git status *"],
        }))["data"]
        assert request["effect"] == "ask"
        await client._call("POST", f"{permission_path}/{request['id']}/reply", {"decision": "always"})
        assert await effect("shell", "git status --short") == "allow"
        assert await effect("shell", "git log -6 --oneline") == "ask"
        await client.request("thread/settings/update", {"threadId": sid, "model": model, "permissions": ":workspace", "approvalPolicy": "on-request", "approvalsReviewer": "auto_review"})
        assert await effect("shell", "git log -6 --oneline") == "allow"
        assert await effect("shell", "git push origin main") == "deny"
        assert await effect("read", ".env") == "ask"
        assert await effect("external_directory", "/outside") == "deny"
        await client._call("POST", f"/api/session/{sid}/shell", {
            "command": 'test -S "$SSH_AUTH_SOCK" && touch ssh-agent-visible',
        })
        async with asyncio.timeout(5):
            while not (project / "ssh-agent-visible").exists():
                await asyncio.sleep(0.05)
        sent = await client.request("turn/start", {"threadId": sid, "cwd": str(project), "input": [{"type": "text", "text": "Offline test"}]})
        turn_id = sent["turn"]["id"]
        followup_id = "msg_cxl_offline_steer"
        assert await client.request("turn/steer", {"threadId": sid, "expectedTurnId": turn_id, "messageId": followup_id, "input": [{"type": "text", "text": "Offline follow-up"}]}) == sent
        assert await client.request("opencode/steer-receipt", {"threadId": sid, "messageId": followup_id}) == {"accepted": True}
        found, _, users = await client._visible_replies("/api/session/" + sid, turn_id)
        assert found and turn_id in users
        await client.request("turn/interrupt", {"threadId": sid, "turnId": sent["turn"]["id"]})
    finally:
        await client.close()
    assert not client.is_running
