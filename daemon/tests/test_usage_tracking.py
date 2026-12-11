from __future__ import annotations

from datetime import datetime, timedelta, timezone
import asyncio
from types import SimpleNamespace

import pytest

from codex_lite_daemon.app_services import AppServerUsageService
from codex_lite_daemon.db import Database
from codex_lite_daemon.errors import AppError
from codex_lite_daemon import usage_tracking
from codex_lite_daemon.usage_tracking import UsageTrackingService


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def create_tracker(tmp_path) -> tuple[Database, UsageTrackingService]:
    db = Database(tmp_path / "usage.sqlite")
    db.migrate()
    now = "2026-09-21T00:00:00.000Z"
    db.execute(
        "INSERT INTO projects(id, name, path, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        ("project-a", "Alpha", "/tmp/alpha", now, now),
    )
    db.execute(
        "INSERT INTO projects(id, name, path, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        ("project-b", "Beta", "/tmp/beta", now, now),
    )
    db.execute(
        "INSERT INTO chats(id, project_id, title, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        ("chat-a", "project-a", "First", now, now),
    )
    db.execute(
        "INSERT INTO chats(id, project_id, title, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        ("chat-b", "project-b", "Second", now, now),
    )
    db.execute("INSERT INTO runs(id, chat_id, status) VALUES ('run-a', 'chat-a', 'succeeded')")
    db.execute("INSERT INTO runs(id, chat_id, status) VALUES ('run-b', 'chat-b', 'succeeded')")
    return db, UsageTrackingService(db)


def usage(last_total: int, thread_total: int, *, input_tokens: int = 0, output_tokens: int = 0) -> dict:
    return {
        "last": {
            "inputTokens": input_tokens,
            "cachedInputTokens": 0,
            "cacheWriteInputTokens": 0,
            "outputTokens": output_tokens,
            "reasoningOutputTokens": 0,
            "totalTokens": last_total,
        },
        "total": {
            "inputTokens": thread_total - output_tokens,
            "cachedInputTokens": 0,
            "cacheWriteInputTokens": 0,
            "outputTokens": output_tokens,
            "reasoningOutputTokens": 0,
            "totalTokens": thread_total,
        },
        "modelContextWindow": 200000,
    }


def test_opencode_usage_is_project_scoped_idempotent_and_distinguishes_unknown_cost(tmp_path) -> None:
    db, tracker = create_tracker(tmp_path)
    now = datetime(2026, 9, 21, 12, tzinfo=timezone.utc)
    tokens = {"input": 500, "output": 50, "reasoning": 17, "cache": {"read": 30, "write": 3}}
    sample = {"id": "msg_visible", "completedAtMs": now.timestamp() * 1000, "tokens": tokens, "cost": 0.0123}
    tracker.record_opencode_usage("chat-a", "ses_a", [sample, sample, sample | {"id": "msg_cost_unknown", "cost": None}])
    tracker.record_opencode_usage("chat-b", "ses_b", [sample | {"cost": 1.0}])
    tracker.record_opencode_usage("chat-a", "ses_a", [sample | {"id": "msg_old", "completedAtMs": (now - timedelta(days=35)).timestamp() * 1000}])
    tracker.record_opencode_usage("chat-a", "ses_a", [sample | {"id": "msg_invalid", "tokens": tokens | {"output": float("inf")}}])
    db.execute("UPDATE runs SET accepted_model='opencode:test', status='failed', finished_at=? WHERE id='run-a'", (iso(now),))
    series = tracker.opencode_project_usage("project-a", now)
    assert len(series["days"]) == 14
    assert series["days"][-2]["tokens"] is None
    assert series["days"][-1] == {"date": now.astimezone().date().isoformat(), "tokens": 1200, "estimatedUsd": 0.0123, "costComplete": False}
    assert series["lastRun"] == {"status": "failed", "model": "opencode:test", "observedAt": iso(now)}
    assert tracker.opencode_project_usage("project-b", now)["days"][-1]["estimatedUsd"] == 1.0
    tracker.prune_opencode_usage(now)
    assert db.fetchone("SELECT COUNT(*) AS n FROM opencode_usage_samples")["n"] == 3
    db.close()


def test_opencode_cost_windows_aggregate_rolling_hours_and_distinguish_no_price(tmp_path) -> None:
    db, tracker = create_tracker(tmp_path)
    try:
        now = datetime(2026, 9, 21, 12, 30, tzinfo=timezone.utc)
        tokens = {"input": 10, "output": 2, "reasoning": 0, "cache": {"read": 0, "write": 0}}

        def sample(name, age, cost):
            return {"id": f"msg_{name}", "completedAtMs": (now - age).timestamp() * 1000,
                    "tokens": tokens, "cost": cost}

        tracker.record_opencode_usage("chat-a", "ses_a", [
            sample("older", timedelta(days=7, seconds=1), 10),
            sample("week_start", timedelta(days=7), 2),
            sample("hour_start", timedelta(hours=5), 1),
            sample("midway", timedelta(hours=2, minutes=20), 3),
            sample("no_price", timedelta(minutes=15), None),
            sample("now", timedelta(), 4),
            sample("future", -timedelta(seconds=1), 10),
        ])
        tracker.record_opencode_usage("chat-b", "ses_b", [
            sample("project_b_no_price", timedelta(hours=1), None),
            sample("project_b_zero", timedelta(hours=6), 0),
        ])
        windows = tracker.opencode_project_usage("project-a", now)["costWindows"]
        five = windows["fiveHour"]
        assert five["startAt"] == "2026-09-21T07:30:00.000Z"
        assert five["endAt"] == windows["weekly"]["endAt"] == "2026-09-21T12:30:00.000Z"
        assert five["hourlyCumulativeUsd"] == [0, 1, 1, 4, 4, 8]
        assert five["estimatedUsd"] == 8 and five["totalTokens"] == 48 and not five["costComplete"]
        week = windows["weekly"]
        assert len(week["hourlyCumulativeUsd"]) == 169
        assert week["hourlyCumulativeUsd"][:2] == [0, 2]
        assert week["hourlyCumulativeUsd"][-6:] == [2, 3, 3, 6, 6, 10]
        assert week["estimatedUsd"] == 10

        other = tracker.opencode_project_usage("project-b", now)["costWindows"]
        assert other["fiveHour"]["totalTokens"] == 12
        assert other["fiveHour"]["estimatedUsd"] is None and other["fiveHour"]["hourlyCumulativeUsd"] == []
        assert other["weekly"]["estimatedUsd"] == 0 and other["weekly"]["hourlyCumulativeUsd"] == [0] * 169
        assert tracker.opencode_project_usage("project-a", now + timedelta(days=14))["costWindows"]["weekly"]["totalTokens"] is None
    finally:
        db.close()


def test_usage_samples_are_deduplicated_and_grouped_by_current_windows(tmp_path) -> None:
    db, tracker = create_tracker(tmp_path)
    now = datetime(2026, 9, 21, 12, tzinfo=timezone.utc)
    capacity = {
        "fetchedAt": iso(now),
        "fiveHour": {"windowMinutes": 300, "resetsAt": iso(now + timedelta(hours=2)), "usedPercent": 20},
        "weekly": {"windowMinutes": 10080, "resetsAt": iso(now + timedelta(days=3)), "usedPercent": 40},
    }
    tracker.record_capacity("openai", capacity)
    assert tracker.record_thread_usage(
        run_id="run-a",
        chat_id="chat-a",
        provider="openai",
        thread_id="thread-a",
        turn_id="turn-a",
        token_usage=usage(120, 500, input_tokens=100, output_tokens=20),
        recorded_at=iso(now - timedelta(hours=1)),
    )
    assert not tracker.record_thread_usage(
        run_id="run-a",
        chat_id="chat-a",
        provider="openai",
        thread_id="thread-a",
        turn_id="turn-a",
        token_usage=usage(120, 500, input_tokens=100, output_tokens=20),
        recorded_at=iso(now - timedelta(hours=1)),
    )
    assert tracker.record_thread_usage(
        run_id="run-b",
        chat_id="chat-b",
        provider="openai",
        thread_id="thread-b",
        turn_id="turn-b",
        token_usage=usage(80, 80, input_tokens=60, output_tokens=20),
        recorded_at=iso(now - timedelta(days=2)),
    )

    result = tracker.breakdown("openai", now=now)

    assert result["fiveHour"]["totalTokens"] == 120
    assert result["fiveHour"]["projects"] == [
        {
            "projectId": "project-a",
            "name": "Alpha",
            "inputTokens": 100,
            "cachedInputTokens": 0,
            "cacheWriteInputTokens": 0,
            "outputTokens": 20,
            "reasoningOutputTokens": 0,
            "totalTokens": 120,
        }
    ]
    assert result["weekly"]["totalTokens"] == 200
    assert [item["chatId"] for item in result["weekly"]["chats"]] == ["chat-a", "chat-b"]
    db.close()


def test_new_capacity_window_switches_display_without_deleting_history(tmp_path) -> None:
    db, tracker = create_tracker(tmp_path)
    now = datetime(2026, 9, 21, 12, tzinfo=timezone.utc)
    tracker.record_capacity(
        "openai",
        {"fetchedAt": iso(now), "fiveHour": {"windowMinutes": 300, "resetsAt": iso(now + timedelta(hours=1))}},
    )
    tracker.record_thread_usage(
        run_id="run-a", chat_id="chat-a", provider="openai", thread_id="thread-a", turn_id="turn-a",
        token_usage=usage(50, 50), recorded_at=iso(now),
    )
    assert tracker.breakdown("openai", now=now)["fiveHour"]["totalTokens"] == 50

    later = now + timedelta(hours=2)
    tracker.record_capacity(
        "openai",
        {"fetchedAt": iso(later), "fiveHour": {"windowMinutes": 300, "resetsAt": iso(later + timedelta(hours=5))}},
    )
    assert tracker.breakdown("openai", now=later)["fiveHour"]["totalTokens"] == 0
    assert db.fetchone("SELECT COUNT(*) AS count FROM token_usage_samples")["count"] == 1
    db.close()


class FakeAppServer:
    async def request(self, method: str) -> dict:
        assert method == "account/rateLimits/read"
        now = datetime.now(timezone.utc)
        return {
            "rateLimits": {
                "primary": {
                    "usedPercent": 10,
                    "windowDurationMins": 300,
                    "resetsAt": int((now + timedelta(hours=4)).timestamp()),
                },
                "secondary": {
                    "usedPercent": 25,
                    "windowDurationMins": 10080,
                    "resetsAt": int((now + timedelta(days=6)).timestamp()),
                },
            }
        }


@pytest.mark.asyncio
async def test_capacity_response_includes_observed_breakdown(tmp_path) -> None:
    db, tracker = create_tracker(tmp_path)
    result = await AppServerUsageService(FakeAppServer(), usage_tracking=tracker).read_capacity()
    assert result["breakdown"]["fiveHour"] is not None
    assert result["breakdown"]["weekly"] is not None
    assert result["fiveHour"]["history"] == [{"observedAt": iso(datetime.fromisoformat(result["fetchedAt"])), "remainingPercent": 90}]
    assert result["weekly"]["history"][0]["remainingPercent"] == 75
    sampled = await AppServerUsageService(FakeAppServer(), usage_tracking=tracker).read_capacity(sample_only=True)
    assert "history" not in sampled["weekly"] and "breakdown" not in sampled
    db.close()


@pytest.mark.asyncio
async def test_capacity_response_keeps_history_when_provider_reset_moves_by_one_second(tmp_path, monkeypatch) -> None:
    db, tracker = create_tracker(tmp_path)
    now = datetime(2026, 11, 21, 8, tzinfo=timezone.utc)
    reset = datetime(2026, 11, 26, 23, 5, 27, tzinfo=timezone.utc)
    tracker.record_capacity("openai", {
        "fetchedAt": iso(now - timedelta(hours=1)),
        "weekly": {"windowMinutes": 10080, "resetsAt": iso(reset), "usedPercent": 12},
    })
    monkeypatch.setattr("codex_lite_daemon.app_services.utc_now", lambda: iso(now))

    class JitteredAppServer:
        async def request(self, method):
            assert method == "account/rateLimits/read"
            return {"rateLimits": {"secondary": {
                "windowDurationMins": 10080, "resetsAt": int(reset.timestamp()) - 1, "usedPercent": 14,
            }}}

    result = await AppServerUsageService(JitteredAppServer(), usage_tracking=tracker).read_capacity()
    assert result["weekly"]["resetsAt"] == iso(reset)
    assert result["weekly"]["history"] == [
        {"observedAt": iso(now - timedelta(hours=1)), "remainingPercent": 88},
        {"observedAt": iso(now), "remainingPercent": 86},
    ]
    db.close()


def test_capacity_history_deduplicates_hours_persists_and_resets_independently(tmp_path) -> None:
    db, tracker = create_tracker(tmp_path)
    now = datetime(2026, 9, 21, 12, 15, tzinfo=timezone.utc)
    five_reset = now + timedelta(hours=2)
    week_reset = now + timedelta(days=3)

    def record(at, used, five=five_reset):
        tracker.record_capacity("openai", {
            "fetchedAt": iso(at),
            "fiveHour": {"windowMinutes": 300, "resetsAt": iso(five), "usedPercent": used},
            "weekly": {"windowMinutes": 10080, "resetsAt": iso(week_reset), "usedPercent": used},
        })

    record(now, 10)
    record(now + timedelta(minutes=30), 20, five_reset + timedelta(seconds=1))
    next_hour = now + timedelta(minutes=45)
    record(next_hour, 30, five_reset - timedelta(seconds=1))
    db.close()
    db = Database(tmp_path / "usage.sqlite")
    tracker = UsageTrackingService(db)
    expected = [
        {"observedAt": iso(now), "remainingPercent": 90},
        {"observedAt": iso(next_hour), "remainingPercent": 70},
    ]
    assert tracker.capacity_history("openai", "five_hour", iso(five_reset)) == expected
    new_five = five_reset + timedelta(hours=5)
    record(five_reset, 5, new_five)
    assert tracker.capacity_history("openai", "five_hour", iso(five_reset)) == []
    assert tracker.capacity_history("openai", "five_hour", iso(new_five)) == [
        {"observedAt": iso(five_reset), "remainingPercent": 95},
    ]
    assert tracker.capacity_history("openai", "weekly", iso(week_reset)) == expected + [
        {"observedAt": iso(five_reset), "remainingPercent": 95},
    ]
    record(week_reset, 50, new_five)  # Already expired: do not record a point.
    assert len(tracker.capacity_history("openai", "weekly", iso(week_reset))) == 3
    db.close()


@pytest.mark.asyncio
async def test_hourly_sampler_waits_until_clock_hour_and_stops_on_non_transient_error(monkeypatch) -> None:
    times = iter([
        datetime(2026, 9, 21, 12, 15, tzinfo=timezone.utc),
        datetime(2026, 9, 21, 13, 0, 2, tzinfo=timezone.utc),
    ])
    waits = []
    async def sleep(seconds):
        waits.append(seconds)
    async def sample():
        if len(waits) == 1:
            raise AppError("app_server_timeout", "transient", 504)
        raise AppError("app_server_error", "account not authenticated", 502)
    monkeypatch.setattr(usage_tracking, "datetime", SimpleNamespace(now=lambda _: next(times)))
    monkeypatch.setattr(usage_tracking, "asyncio", SimpleNamespace(sleep=sleep))
    await asyncio.wait_for(usage_tracking.run_hourly_capacity_sampler(sample), timeout=1)
    assert waits == [2700, 3598]
