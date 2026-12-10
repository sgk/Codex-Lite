import asyncio
import json
import os

import httpx
import pytest

from codex_lite_daemon.app_server import SERVER_REQUEST_ID_KEY
from codex_lite_daemon.deepseek import model_provider_for_model
from codex_lite_daemon.errors import AppError
from codex_lite_daemon.opencode import OpenCodeClient


@pytest.mark.asyncio
async def test_opencode_accepts_once_routes_approval_and_projects_final(tmp_path, monkeypatch):
    client = OpenCodeClient(tmp_path)
    session = "ses_first"
    calls = []
    finished = asyncio.Event()
    original_sleep = asyncio.sleep

    async def transport(request):
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, path, body))
        if path == "/api/integration":
            return httpx.Response(200, json={"data": [{"id": "openai", "connections": [{"type": "credential", "method": "key"}]}]})
        if path == "/api/session/active":
            return httpx.Response(200, json={"data": {session: {"type": "running"}} if not finished.is_set() and any(p.endswith("/prompt") for _, p, _ in calls) else {}})
        if path == "/api/session/" + session:
            assert str(tmp_path) == str(tmp_path.resolve())
            return httpx.Response(200, json={"data": {"location": {"directory": str(tmp_path)}, "model": {"providerID": "openai"}, "outcome": "succeeded"}})
        if path.endswith("/prompt"):
            assert body == {"text": "確認"}
            return httpx.Response(200, json={"data": {"id": "msg_current"}})
        if path.endswith("/permission"):
            return httpx.Response(200, json={"data": [{"id": "per_once", "action": "shell", "resources": ["git status"]}]})
        if path.endswith("/reply"):
            assert body == {"decision": "once"}
            finished.set()
            return httpx.Response(204)
        if path.endswith("/message"):
            rows = [{"id": "msg_current", "type": "user"}, {"id": "msg_prior", "type": "assistant"}]
            if finished.is_set():
                rows.insert(0, {"id": "msg_reply", "type": "assistant", "content": [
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
        with pytest.raises(AppError, match="今回のみ"):
            await client.respond_server_request("per_once", {"decision": "acceptForSession"})
        await client.respond_server_request("per_once", {"decision": "accept"})
        reply = await asyncio.wait_for(queue.get(), 2)
        assert reply.params["item"]["text"] == "確認しました"
        assert (await asyncio.wait_for(queue.get(), 2)).params["turn"]["status"] == "completed"
        assert other.empty()
        assert sum(path.endswith("/prompt") for _, path, _ in calls) == 1
    assert model_provider_for_model("opencode:gpt-test") == "opencode"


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


@pytest.mark.asyncio
async def test_opencode_v2_offline(tmp_path, monkeypatch):
    binary = os.environ.get("CODEX_LITE_OFFLINE_OPENCODE_BIN")
    if not binary:
        pytest.skip("requires OpenCode v2 in an isolated network namespace")
    with open("/proc/self/net/dev", encoding="utf-8") as interfaces:
        assert [line.split(":")[0].strip() for line in interfaces if ":" in line] == ["lo"]
    for key in ("DATA", "CONFIG", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{key}_HOME", str(tmp_path / key))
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
        sent = await client.request("turn/start", {"threadId": sid, "cwd": str(project), "input": [{"type": "text", "text": "Offline test"}]})
        found, _ = await client._visible_replies("/api/session/" + sid, sent["turn"]["id"])
        assert found
        await client.request("turn/interrupt", {"threadId": sid, "turnId": sent["turn"]["id"]})
    finally:
        await client.close()
    assert not client.is_running
