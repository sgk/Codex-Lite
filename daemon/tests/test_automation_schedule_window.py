from datetime import datetime, timezone

import pytest

from codex_lite_daemon.automation_service import AutomationService, ScheduleWindow, _next_run_at, _run_due_automations
from codex_lite_daemon.db import Database
from codex_lite_daemon.services import ChatService, ProjectService
from test_api import linux_tmp_path, make_test_config


def utc(local: str) -> str:
    return datetime.fromisoformat(local).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@pytest.mark.parametrize(("kind", "value", "next_local"), [
    ("interval_minutes", 60, "2026-11-23T09:00:00"),
    ("hourly_minute", 15, "2026-11-23T09:15:00"),
    ("daily_time", 570, "2026-11-23T09:30:00"),
])
def test_weekday_and_time_conditions_apply_to_all_schedules(kind, value, next_local):
    window = ScheduleWindow().updated([1, 2, 3, 4, 5], 540, 1020)
    # Friday after the last eligible occurrence for each schedule.
    assert _next_run_at(kind, value, utc("2026-11-20T17:00:01"), window) == utc(next_local)
    assert _next_run_at(kind, value, utc("2026-11-21T12:00:00"), window) == utc(next_local)


def test_window_includes_both_boundary_minutes_and_uses_calendar_weekday():
    window = ScheduleWindow().updated([1], 22 * 60, 2 * 60)
    assert window.allows(datetime(2026, 11, 23, 0, 0))
    assert window.allows(datetime(2026, 11, 23, 2, 0, 59))
    assert not window.allows(datetime(2026, 11, 23, 2, 1))
    assert window.allows(datetime(2026, 11, 23, 22, 0))
    assert not window.allows(datetime(2026, 11, 24, 1, 0))
    assert _next_run_at("interval_minutes", 5, utc("2026-11-23T02:01:00"), window) == utc("2026-11-23T22:00:00")


def test_fixed_schedule_without_a_matching_minute_has_no_next_run():
    window = ScheduleWindow().updated([1], 540, 540)
    now = utc("2026-11-23T09:00:00")
    assert _next_run_at("hourly_minute", 15, now, window) is None
    assert _next_run_at("daily_time", 541, now, window) is None
    assert _next_run_at("daily_time", 540, now, window) == utc("2026-11-30T09:00:00")


@pytest.mark.asyncio
async def test_overdue_automation_does_not_run_outside_window_but_manual_run_is_allowed(linux_tmp_path, monkeypatch):
    db = Database(make_test_config(linux_tmp_path).database_path)
    now = utc("2026-11-20T16:00:00")
    monkeypatch.setattr("codex_lite_daemon.automation_service.utc_now", lambda: now)
    calls = []

    class Runner:
        async def start_message_run(self, project_id, chat_id, prompt, *, execution_environment):
            assert execution_environment == "chat"
            calls.append(prompt)
            return {"id": "run"}

    try:
        db.migrate()
        projects = ProjectService(db, make_test_config(linux_tmp_path))
        chats = ChatService(db, projects)
        service = AutomationService(db, projects, chats)
        project = projects.create_project(str(linux_tmp_path))["id"]
        chat = chats.create_chat(project, "chat")["id"]
        item = service.create_automation(project, chat, "scheduled", "check", 15,
                                         weekdays=[1, 5], start_minute=540, end_minute=1020)
        assert item["nextRunAt"] == utc("2026-11-20T16:15:00")

        now = utc("2026-11-20T17:01:00")
        await _run_due_automations(service, Runner())
        assert calls == []
        assert service.get_automation(project, chat, item["id"])["nextRunAt"] == utc("2026-11-23T09:00:00")
        await service.run_now(project, chat, item["id"], Runner())
        assert calls == ["check"]

        now = utc("2026-11-23T09:00:00")
        await _run_due_automations(service, Runner())
        assert calls == ["check", "check"]
    finally:
        db.close()


def test_migration_keeps_existing_rows_unrestricted(linux_tmp_path):
    cfg = make_test_config(linux_tmp_path)
    db = Database(cfg.database_path)
    try:
        db.migrate()
        projects = ProjectService(db, cfg)
        chats = ChatService(db, projects)
        service = AutomationService(db, projects, chats)
        project = projects.create_project(str(linux_tmp_path))["id"]
        chat = chats.create_chat(project, "legacy")["id"]
        before = service.create_automation(project, chat, "legacy", "prompt", 9, schedule_kind="daily_time")
        for column in ("weekday_mask", "start_minute", "end_minute"):
            db.execute(f"ALTER TABLE automations DROP COLUMN {column}")
        db.migrate()
        assert service.list_automations(project, chat) == [before]
    finally:
        db.close()
