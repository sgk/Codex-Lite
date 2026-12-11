from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from .db import Database
from .errors import AppError
from .util.time import utc_now


_TOKEN_FIELDS = (
    "inputTokens",
    "cachedInputTokens",
    "cacheWriteInputTokens",
    "outputTokens",
    "reasoningOutputTokens",
    "totalTokens",
)
_RESET_JITTER = timedelta(seconds=5)
OPENCODE_USAGE_DAYS = 14
OPENCODE_USAGE_RETENTION_DAYS = 30
OPENCODE_WEEK_HOURS = 7 * 24


class UsageTrackingService:
    """Persist observed per-turn usage and aggregate it into account windows."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def record_opencode_usage(self, chat_id: str, thread_id: str, samples: list[dict[str, Any]]) -> None:
        project = self.db.fetchone("SELECT project_id FROM chats WHERE id = ?", (chat_id,))
        if project is None:
            return
        rows = []
        for sample in samples:
            tokens = sample.get("tokens")
            message_id = sample.get("id")
            completed = sample.get("completedAtMs")
            if not isinstance(tokens, dict) or not isinstance(message_id, str) or not message_id.startswith("msg_"):
                continue
            if not isinstance(completed, (int, float)) or not 0 < completed < 253402300799000:
                continue
            recorded = _format_time(datetime.fromtimestamp(completed / 1000, tz=timezone.utc))
            cache = tokens.get("cache")
            if not isinstance(cache, dict):
                continue
            parts = [tokens.get(key) for key in ("input", "output", "reasoning")] + [cache.get(key) for key in ("read", "write")]
            if any(not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 10**12 or int(value) != value for value in parts):
                continue
            cost = sample.get("cost")
            if not isinstance(cost, (int, float)) or isinstance(cost, bool) or not 0 <= cost <= 10**9:
                cost = None
            rows.append((project["project_id"], thread_id, message_id, recorded, sum(map(int, parts)), cost))
        if rows:
            self.db.executemany("""INSERT OR IGNORE INTO opencode_usage_samples
                (project_id, thread_id, message_id, recorded_at, total_tokens, estimated_usd) VALUES (?, ?, ?, ?, ?, ?)""", rows)

    def opencode_project_usage(self, project_id: str, now: datetime | None = None) -> dict[str, Any]:
        as_of = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
        today = as_of.astimezone().date()
        # Keep the daily summary for older clients during an independent desktop/Web deployment.
        first_day = today - timedelta(days=OPENCODE_USAGE_DAYS - 1)
        rows = self.db.fetchall("""SELECT date(recorded_at, 'localtime') AS day, SUM(total_tokens) AS tokens,
                SUM(estimated_usd) AS cost, COUNT(estimated_usd) AS priced, COUNT(*) AS samples
            FROM opencode_usage_samples
            WHERE project_id = ? AND recorded_at >= ? AND date(recorded_at, 'localtime') BETWEEN ? AND ?
            GROUP BY day ORDER BY day""", (project_id, (first_day - timedelta(days=1)).isoformat(), first_day.isoformat(), today.isoformat()))
        by_day = {row["day"]: row for row in rows}
        days = []
        for index in range(OPENCODE_USAGE_DAYS):
            day = (first_day + timedelta(days=index)).isoformat()
            row = by_day.get(day)
            days.append({"date": day, "tokens": row["tokens"] if row else None,
                         "estimatedUsd": row["cost"] if row else None,
                         "costComplete": row is not None and row["priced"] == row["samples"]})
        recent = self.db.fetchone("""SELECT r.status, r.accepted_model, COALESCE(r.finished_at, r.started_at) AS observed_at
            FROM chats c JOIN runs r ON c.id = r.chat_id
            WHERE c.project_id = ? AND (r.provider = 'opencode' OR r.accepted_model LIKE 'opencode:%')
                AND COALESCE(r.finished_at, r.started_at) IS NOT NULL
            ORDER BY observed_at DESC, r.rowid DESC LIMIT 1""", (project_id,))
        return {"days": days, "costWindows": self._opencode_cost_windows(project_id, as_of),
                "lastRun": ({"status": recent["status"], "model": recent["accepted_model"],
                             "observedAt": recent["observed_at"]} if recent else None)}

    def _opencode_cost_windows(self, project_id: str, as_of: datetime) -> dict[str, Any]:
        week_start = as_of - timedelta(hours=OPENCODE_WEEK_HOURS)
        # Anchor both rolling windows at the same time, including the current observation in the last bin.
        rows = self.db.fetchall("""SELECT min(?, (unixepoch(recorded_at) - ?) / 3600) AS hour,
                SUM(total_tokens) AS tokens, SUM(estimated_usd) AS cost, COUNT(estimated_usd) AS priced, COUNT(*) AS samples
            FROM opencode_usage_samples
            WHERE project_id = ? AND recorded_at >= ? AND recorded_at <= ?
            GROUP BY hour""", (OPENCODE_WEEK_HOURS - 1, int(week_start.timestamp()),
                               project_id, _format_time(week_start), _format_time(as_of)))
        by_hour = {row["hour"]: row for row in rows}
        windows = {}
        for key, hours in (("fiveHour", 5), ("weekly", OPENCODE_WEEK_HOURS)):
            hourly_cumulative_usd = [0.0]
            tokens = priced = samples = 0
            for hour in range(OPENCODE_WEEK_HOURS - hours, OPENCODE_WEEK_HOURS):
                row = by_hour.get(hour)
                if row is not None:
                    tokens += row["tokens"]
                    priced += row["priced"]
                    samples += row["samples"]
                hourly_cumulative_usd.append(hourly_cumulative_usd[-1] + ((row["cost"] or 0) if row is not None else 0))
            windows[key] = {
                "startAt": _format_time(as_of - timedelta(hours=hours)),
                "endAt": _format_time(as_of),
                "totalTokens": tokens if samples else None,
                "estimatedUsd": hourly_cumulative_usd[-1] if priced else None,
                "costComplete": bool(samples and samples == priced),
                "hourlyCumulativeUsd": hourly_cumulative_usd if priced else [],
            }
        return windows

    def prune_opencode_usage(self, now: datetime | None = None) -> None:
        cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=OPENCODE_USAGE_RETENTION_DAYS)
        self.db.execute("DELETE FROM opencode_usage_samples WHERE recorded_at < ?", (_format_time(cutoff),))

    def record_thread_usage(
        self,
        *,
        run_id: str,
        chat_id: str,
        provider: str,
        thread_id: str,
        turn_id: str,
        token_usage: Any,
        recorded_at: str | None = None,
    ) -> bool:
        if not isinstance(token_usage, dict):
            return False
        last = token_usage.get("last")
        total = token_usage.get("total")
        if not isinstance(last, dict) or not isinstance(total, dict):
            return False
        last_values = {field: _token_count(last.get(field)) for field in _TOKEN_FIELDS}
        total_values = {field: _token_count(total.get(field)) for field in _TOKEN_FIELDS}
        signature = json.dumps(total_values, sort_keys=True, separators=(",", ":"))
        context_window = token_usage.get("modelContextWindow")
        context_window_value = _token_count(context_window) if isinstance(context_window, int) else None
        cursor = self.db.execute(
            """
            INSERT OR IGNORE INTO token_usage_samples(
              run_id, chat_id, provider, thread_id, turn_id, recorded_at,
              input_tokens, cached_input_tokens, cache_write_input_tokens,
              output_tokens, reasoning_output_tokens, total_tokens,
              thread_total_signature, model_context_window
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                chat_id,
                provider,
                thread_id,
                turn_id,
                recorded_at or utc_now(),
                last_values["inputTokens"],
                last_values["cachedInputTokens"],
                last_values["cacheWriteInputTokens"],
                last_values["outputTokens"],
                last_values["reasoningOutputTokens"],
                last_values["totalTokens"],
                signature,
                context_window_value,
            ),
        )
        return cursor.rowcount > 0

    def record_capacity(self, provider: str, capacity: dict[str, Any]) -> dict[str, str]:
        cycle_ends: dict[str, str] = {}
        observed = _parse_time(str(capacity.get("fetchedAt") or utc_now()))
        if observed is None:
            return cycle_ends
        fetched_at = _format_time(observed)
        hour_at = _format_time(observed.replace(minute=0, second=0, microsecond=0))
        for key, kind in (("fiveHour", "five_hour"), ("weekly", "weekly")):
            window = capacity.get(key)
            if not isinstance(window, dict):
                continue
            minutes = window.get("windowMinutes")
            resets_at = window.get("resetsAt")
            if not isinstance(minutes, int) or minutes <= 0 or not isinstance(resets_at, str):
                continue
            reset_time = _parse_time(resets_at)
            if reset_time is None:
                continue
            used_percent = window.get("usedPercent")
            valid_percent = (
                isinstance(used_percent, (int, float)) and not isinstance(used_percent, bool)
                and math.isfinite(used_percent) and 0 <= used_percent <= 100
            )
            with self.db.transaction():
                previous = self.db.fetchone(
                    "SELECT window_minutes, resets_at FROM usage_windows WHERE provider = ? AND window_kind = ?",
                    (provider, kind),
                )
                if previous is not None and previous["window_minutes"] == minutes:
                    previous_reset = _parse_time(previous["resets_at"])
                    # Compare to the cycle's original end, not the latest
                    # response, so small successive shifts cannot accumulate.
                    if previous_reset is not None and abs(reset_time - previous_reset) <= _RESET_JITTER:
                        reset_time = previous_reset
                start_time = reset_time - timedelta(minutes=minutes)
                cycle_end = _format_time(reset_time)
                self._record_capacity_window(
                    provider, kind, minutes, _format_time(start_time), cycle_end, fetched_at,
                    float(used_percent) if valid_percent else None,
                )
                if valid_percent and start_time <= observed < reset_time:
                    self.db.execute(
                        """
                        INSERT OR IGNORE INTO usage_capacity_samples
                            (provider, window_kind, resets_at, hour_at, observed_at, remaining_percent)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (provider, kind, cycle_end, hour_at, fetched_at, 100.0 - used_percent),
                    )
                cycle_ends[key] = cycle_end
        return cycle_ends

    def _record_capacity_window(self, provider: str, kind: str, minutes: int, start_at: str,
                                resets_at: str, fetched_at: str, used_percent: float | None) -> None:
        self.db.execute(
            "DELETE FROM usage_capacity_samples WHERE provider = ? AND window_kind = ? AND resets_at <> ?",
            (provider, kind, resets_at),
        )
        self.db.execute(
            """
            INSERT INTO usage_windows(provider, window_kind, window_minutes, start_at, resets_at, used_percent, fetched_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider, window_kind) DO UPDATE SET
              window_minutes = excluded.window_minutes,
              start_at = excluded.start_at,
              resets_at = excluded.resets_at,
              used_percent = excluded.used_percent,
              fetched_at = excluded.fetched_at
            """,
            (provider, kind, minutes, start_at, resets_at, used_percent, fetched_at),
        )

    def capacity_history(self, provider: str, kind: str, resets_at: str | None) -> list[dict[str, Any]]:
        reset = _parse_time(resets_at) if isinstance(resets_at, str) else None
        if reset is None:
            return []
        rows = self.db.fetchall(
            """SELECT observed_at, remaining_percent FROM usage_capacity_samples
               WHERE provider = ? AND window_kind = ? AND resets_at = ? ORDER BY hour_at""",
            (provider, kind, _format_time(reset)),
        )
        return [{"observedAt": row["observed_at"], "remainingPercent": row["remaining_percent"]} for row in rows]

    def breakdown(self, provider: str, now: datetime | None = None) -> dict[str, Any]:
        current_time = now or datetime.now(timezone.utc)
        captured = self.db.fetchone(
            "SELECT MIN(recorded_at) AS captured_since FROM token_usage_samples WHERE provider = ?",
            (provider,),
        )
        result: dict[str, Any] = {
            "capturedSince": captured.get("captured_since") if captured else None,
            "fiveHour": None,
            "weekly": None,
        }
        for kind, key in (("five_hour", "fiveHour"), ("weekly", "weekly")):
            window = self.db.fetchone(
                "SELECT * FROM usage_windows WHERE provider = ? AND window_kind = ?",
                (provider, kind),
            )
            if window is None:
                continue
            reset_time = _parse_time(str(window["resets_at"]))
            if reset_time is None or current_time >= reset_time:
                continue
            result[key] = self._aggregate_window(provider, window)
        return result

    def _aggregate_window(self, provider: str, window: dict[str, Any]) -> dict[str, Any]:
        select_metrics = """
          SUM(s.input_tokens) AS input_tokens,
          SUM(s.cached_input_tokens) AS cached_input_tokens,
          SUM(s.cache_write_input_tokens) AS cache_write_input_tokens,
          SUM(s.output_tokens) AS output_tokens,
          SUM(s.reasoning_output_tokens) AS reasoning_output_tokens,
          SUM(s.total_tokens) AS total_tokens
        """
        range_sql = """
          s.provider = ?
          AND julianday(s.recorded_at) >= julianday(?)
          AND julianday(s.recorded_at) < julianday(?)
        """
        params = (provider, window["start_at"], window["resets_at"])
        totals = self.db.fetchone(
            f"SELECT {select_metrics} FROM token_usage_samples s WHERE {range_sql}",
            params,
        ) or {}
        projects = self.db.fetchall(
            f"""
            SELECT p.id AS project_id, p.name AS project_name, {select_metrics}
            FROM token_usage_samples s
            JOIN chats c ON c.id = s.chat_id
            JOIN projects p ON p.id = c.project_id
            WHERE {range_sql}
            GROUP BY p.id, p.name
            ORDER BY total_tokens DESC, p.name COLLATE NOCASE
            """,
            params,
        )
        chats = self.db.fetchall(
            f"""
            SELECT c.id AS chat_id, c.project_id, p.name AS project_name, c.title, {select_metrics}
            FROM token_usage_samples s
            JOIN chats c ON c.id = s.chat_id
            JOIN projects p ON p.id = c.project_id
            WHERE {range_sql}
            GROUP BY c.id, c.project_id, p.name, c.title
            ORDER BY total_tokens DESC, c.title COLLATE NOCASE
            """,
            params,
        )
        return {
            "startAt": window["start_at"],
            "resetsAt": window["resets_at"],
            **_metric_output(totals),
            "projects": [_group_output(row, "project") for row in projects],
            "chats": [_group_output(row, "chat") for row in chats],
        }


async def run_hourly_capacity_sampler(sample: Callable[[], Awaitable[dict]]) -> None:
    """Sample once per hour while the daemon is up; never backfill downtime."""
    logger = logging.getLogger(__name__)
    while True:
        now = datetime.now(timezone.utc)
        next_hour = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        await asyncio.sleep((next_hour - now).total_seconds())
        try:
            await sample()
        except AppError as exc:
            # Retry transient transport failures at the next scheduled hour only.
            logger.warning("Hourly capacity sample failed: %s", exc.code)
            if exc.code not in {"app_server_timeout", "app_server_closed", "app_server_not_running", "usage_unavailable"}:
                return
        except Exception:
            logger.exception("Hourly capacity sampling stopped")
            return


def _token_count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _parse_time(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _metric_output(row: dict[str, Any]) -> dict[str, int]:
    return {
        "inputTokens": int(row.get("input_tokens") or 0),
        "cachedInputTokens": int(row.get("cached_input_tokens") or 0),
        "cacheWriteInputTokens": int(row.get("cache_write_input_tokens") or 0),
        "outputTokens": int(row.get("output_tokens") or 0),
        "reasoningOutputTokens": int(row.get("reasoning_output_tokens") or 0),
        "totalTokens": int(row.get("total_tokens") or 0),
    }


def _group_output(row: dict[str, Any], kind: str) -> dict[str, Any]:
    identity = (
        {"projectId": row["project_id"], "name": row["project_name"]}
        if kind == "project"
        else {
            "chatId": row["chat_id"],
            "projectId": row["project_id"],
            "projectName": row["project_name"],
            "title": row["title"],
        }
    )
    return identity | _metric_output(row)
