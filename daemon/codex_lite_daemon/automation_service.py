from __future__ import annotations

import asyncio
import inspect
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Protocol

from .db import Database
from .errors import AppError
from .models import automation_out
from .services import ChatService, ProjectService
from .util.ids import new_id
from .util.time import utc_now


class AutomationRunner(Protocol):
    async def start_message_run(self, project_id: str, chat_id: str, content: str, *, execution_environment: str) -> dict:
        ...


class AutomationService:
    def __init__(self, db: Database, projects: ProjectService, chats: ChatService) -> None:
        self.db = db
        self.projects = projects
        self.chats = chats
        self._change_listener: Callable[[str | None], None] | None = None

    def set_change_listener(self, listener: Callable[[str | None], None] | None) -> None:
        self._change_listener = listener

    def _notify_changed(self, chat_id: str) -> None:
        if self._change_listener is not None:
            self._change_listener(chat_id)

    def list_automations(self, project_id: str, chat_id: str) -> list[dict]:
        self.chats.get_chat_row(project_id, chat_id)
        rows = self.db.fetchall(
            "SELECT * FROM automations WHERE project_id = ? AND chat_id = ? ORDER BY created_at ASC",
            (project_id, chat_id),
        )
        return [automation_out(row) for row in rows]

    def create_automation(
        self,
        project_id: str,
        chat_id: str,
        name: str,
        prompt: str,
        interval_minutes: int,
        enabled: bool = True,
        schedule_kind: str = "interval_minutes",
        *,
        execution_environment: str = "chat",
        weekdays: list[int] | None = None,
        start_minute: int | None = None,
        end_minute: int | None = None,
    ) -> dict:
        self._ensure_chat_can_automate(project_id, chat_id, enabled)
        now = utc_now()
        clean_name = _clean_required(name, "Automation name must not be empty.")
        clean_prompt = _clean_prompt_required(prompt, "Automation prompt must not be empty.")
        kind, schedule_value = _validated_schedule(schedule_kind, interval_minutes)
        environment = _validated_execution_environment(execution_environment)
        window = ScheduleWindow().updated(weekdays, start_minute, end_minute)
        automation_id = new_id("aut")
        self.db.execute(
            """
            INSERT INTO automations(id, project_id, chat_id, name, prompt, schedule_kind, interval_minutes, execution_environment,
                                    weekday_mask, start_minute, end_minute, enabled, running,
                                    next_run_at, last_run_at, last_error, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, NULL, ?, ?)
            """,
            (automation_id, project_id, chat_id, clean_name, clean_prompt, kind, schedule_value, environment,
             window.weekday_mask, window.start_minute, window.end_minute, int(enabled),
             _next_run_at(kind, schedule_value, now, window) if enabled else None, now, now),
        )
        self._notify_changed(chat_id)
        return self.get_automation(project_id, chat_id, automation_id)

    def get_automation(self, project_id: str, chat_id: str, automation_id: str) -> dict:
        self.chats.get_chat_row(project_id, chat_id)
        row = self.db.fetchone(
            "SELECT * FROM automations WHERE id = ? AND project_id = ? AND chat_id = ?",
            (automation_id, project_id, chat_id),
        )
        if row is None:
            raise AppError("automation_not_found", "Automation was not found.", 404)
        return automation_out(row)

    def update_automation(
        self,
        project_id: str,
        chat_id: str,
        automation_id: str,
        name: str | None = None,
        prompt: str | None = None,
        interval_minutes: int | None = None,
        enabled: bool | None = None,
        schedule_kind: str | None = None,
        *,
        execution_environment: str | None = None,
        weekdays: list[int] | None = None,
        start_minute: int | None = None,
        end_minute: int | None = None,
    ) -> dict:
        current = self._get_automation_row(project_id, chat_id, automation_id)
        environment = _validated_execution_environment(current["execution_environment"] if execution_environment is None else execution_environment)
        new_enabled = bool(current["enabled"]) if enabled is None else bool(enabled)
        self._ensure_chat_can_automate(project_id, chat_id, new_enabled)
        clean_name = current["name"] if name is None else _clean_required(name, "Automation name must not be empty.")
        clean_prompt = current["prompt"] if prompt is None else _clean_prompt_required(prompt, "Automation prompt must not be empty.")
        kind, schedule_value = _validated_schedule(
            str(current["schedule_kind"] if schedule_kind is None else schedule_kind),
            int(current["interval_minutes"] if interval_minutes is None else interval_minutes),
        )
        previous_window = ScheduleWindow.from_row(current)
        window = previous_window.updated(weekdays, start_minute, end_minute)
        now = utc_now()
        schedule_changed = (kind, schedule_value, window) != (current["schedule_kind"], current["interval_minutes"], previous_window)
        next_run_at = _next_run_at(kind, schedule_value, now, window) if new_enabled and (not bool(current["enabled"]) or schedule_changed) else current.get("next_run_at")
        if not new_enabled:
            next_run_at = None
        self.db.execute(
            """
            UPDATE automations
            SET name = ?, prompt = ?, schedule_kind = ?, interval_minutes = ?, execution_environment = ?, weekday_mask = ?, start_minute = ?, end_minute = ?,
                enabled = ?, next_run_at = ?, last_error = CASE WHEN ? THEN NULL ELSE last_error END, updated_at = ?
            WHERE id = ?
            """,
            (clean_name, clean_prompt, kind, schedule_value, environment, window.weekday_mask, window.start_minute, window.end_minute,
             int(new_enabled), next_run_at, int(new_enabled), now, automation_id),
        )
        self._notify_changed(chat_id)
        return self.get_automation(project_id, chat_id, automation_id)

    def delete_automation(self, project_id: str, chat_id: str, automation_id: str) -> None:
        self._get_automation_row(project_id, chat_id, automation_id)
        self.db.execute("DELETE FROM automations WHERE id = ?", (automation_id,))
        self._notify_changed(chat_id)

    async def run_now(self, project_id: str, chat_id: str, automation_id: str, runner: AutomationRunner) -> dict:
        automation = self._get_automation_row(project_id, chat_id, automation_id)
        if not bool(automation["enabled"]):
            raise AppError("automation_disabled", "Disabled automations cannot be run.", 409)
        if bool(automation["running"]):
            raise AppError("automation_already_running", "Automation is already running.", 409)
        self._ensure_chat_can_automate(project_id, chat_id, enabled=True)
        self.mark_running(automation_id)
        run = await _execute_automation(self, runner, automation)
        return {"automation": self.get_automation(project_id, chat_id, automation_id), "run": run}

    def recover_running(self) -> None:
        self.db.execute("UPDATE automations SET running = 0 WHERE running = 1")

    def due_automations(self, now: str) -> list[dict]:
        return self.db.fetchall(
            """
            SELECT id FROM automations
            WHERE enabled = 1 AND running = 0 AND next_run_at IS NOT NULL AND julianday(next_run_at) <= julianday(?)
            ORDER BY next_run_at ASC
            LIMIT 5
            """,
            (now,),
        )

    def mark_running(self, automation_id: str) -> None:
        self.db.execute("UPDATE automations SET running = 1, updated_at = ? WHERE id = ?", (utc_now(), automation_id))

    def claim_due(self, automation_id: str, now: str) -> dict | None:
        # Re-read before each dispatch: a previous item's await can cross the
        # end of a window or let an edit change the schedule.
        with self.db.transaction():
            current = self.db.fetchone("SELECT * FROM automations WHERE id = ?", (automation_id,))
            if not current or not current["enabled"] or current["running"] or not current["next_run_at"]:
                return None
            scheduled = _parse_utc(current["next_run_at"])
            observed = _parse_utc(now)
            if scheduled > observed:
                return None
            window = ScheduleWindow.from_row(current)
            if not window.allows(observed.astimezone()):
                # Drop the missed occurrence, without adding another full
                # interval to an already elapsed interval schedule.
                next_run = _next_run_at(current["schedule_kind"], current["interval_minutes"], now, window,
                                        interval_due=True)
                self.db.execute("UPDATE automations SET next_run_at = ?, updated_at = ? WHERE id = ?",
                                (next_run, now, automation_id))
                return None
            self.mark_running(automation_id)
            return current

    def mark_finished(self, automation_id: str, error: str | None = None) -> None:
        now = utc_now()
        with self.db.transaction():
            current = self.db.fetchone("SELECT * FROM automations WHERE id = ?", (automation_id,))
            if current is None:
                return
            next_run = (_next_run_at(current["schedule_kind"], current["interval_minutes"], now, ScheduleWindow.from_row(current))
                        if current["enabled"] else None)
            self.db.execute(
                """
                UPDATE automations
                SET running = 0, last_run_at = ?, next_run_at = ?, last_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, next_run, error, now, automation_id),
            )

    def disable(self, automation_id: str, error: str) -> None:
        automation = self.db.fetchone("SELECT chat_id FROM automations WHERE id = ?", (automation_id,))
        now = utc_now()
        self.db.execute(
            "UPDATE automations SET enabled = 0, running = 0, next_run_at = NULL, last_error = ?, updated_at = ? WHERE id = ?",
            (error, now, automation_id),
        )
        if automation is not None:
            self._notify_changed(str(automation["chat_id"]))

    def _get_automation_row(self, project_id: str, chat_id: str, automation_id: str) -> dict:
        self.chats.get_chat_row(project_id, chat_id)
        row = self.db.fetchone(
            "SELECT * FROM automations WHERE id = ? AND project_id = ? AND chat_id = ?",
            (automation_id, project_id, chat_id),
        )
        if row is None:
            raise AppError("automation_not_found", "Automation was not found.", 404)
        return row

    def _ensure_chat_can_automate(self, project_id: str, chat_id: str, enabled: bool) -> None:
        chat = self.chats.get_chat_row(project_id, chat_id)
        if not enabled:
            return
        if chat.get("archived_at"):
            raise AppError("automation_chat_archived", "Archived chats cannot run automations.", 409)
        if not bool(chat.get("can_continue", 1)):
            raise AppError("automation_chat_read_only", str(chat.get("continue_disabled_reason") or "This chat cannot be continued."), 409)


async def run_automation_scheduler(service: AutomationService, runner: AutomationRunner, stop_event: asyncio.Event) -> None:
    service.recover_running()
    while not stop_event.is_set():
        try:
            await _run_due_automations(service, runner)
        except Exception as exc:
            _log_scheduler_error("automation_scheduler_error", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=15)
        except TimeoutError:
            pass


async def _run_due_automations(service: AutomationService, runner: AutomationRunner) -> None:
    for item in service.due_automations(utc_now()):
        if automation := service.claim_due(str(item["id"]), utc_now()):
            await _execute_automation(service, runner, automation)


async def _execute_automation(service: AutomationService, runner: AutomationRunner, automation: dict) -> dict | None:
    automation_id = str(automation["id"])
    try:
        chat = service.chats.get_chat_row(str(automation["project_id"]), str(automation["chat_id"]))
        if chat.get("archived_at"):
            service.disable(automation_id, "チャットがアーカイブ済みのため無効化しました。")
            return None
        if not bool(chat.get("can_continue", 1)):
            service.disable(automation_id, str(chat.get("continue_disabled_reason") or "チャットを継続できないため無効化しました。"))
            return None
        result = runner.start_message_run(
            str(automation["project_id"]), str(automation["chat_id"]), str(automation["prompt"]),
            execution_environment=automation["execution_environment"],
        )
        if inspect.isawaitable(result):
            result = await result
        service.mark_finished(automation_id)
        return result if isinstance(result, dict) else None
    except Exception as exc:
        service.mark_finished(automation_id, _short_error(exc))
        _log_scheduler_error("automation_run_error", exc, automation_id)
        return None


def _validated_execution_environment(value: str) -> str:
    if value not in {"chat", "wsl", "windows"}:
        raise AppError("automation_invalid_execution_environment", "実行環境は「チャットに従う」「WSL」「Windows」から選択してください。", 422)
    return value


def _clean_required(value: str, message: str) -> str:
    text = " ".join((value or "").split())
    if not text:
        raise AppError("validation_error", message, 400)
    return text


def _clean_prompt_required(value: str, message: str) -> str:
    text = (value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise AppError("validation_error", message, 400)
    return text


def _validated_schedule(schedule_kind: str, schedule_value: int) -> tuple[str, int]:
    kind = (schedule_kind or "").strip()
    value = int(schedule_value)
    if kind == "interval_minutes" and value >= 1:
        return kind, value
    if kind == "hourly_minute" and 0 <= value <= 59:
        return kind, value
    if kind == "daily_time" and 0 <= value <= 1439:
        return kind, value
    raise AppError("validation_error", "Automation schedule is invalid.", 400)


@dataclass(frozen=True)
class ScheduleWindow:
    weekday_mask: int = 127
    start_minute: int = 0
    end_minute: int = 1439

    @classmethod
    def from_row(cls, row: dict) -> ScheduleWindow:
        return cls(row["weekday_mask"], row["start_minute"], row["end_minute"])

    def updated(self, weekdays: list[int] | None, start_minute: int | None, end_minute: int | None) -> ScheduleWindow:
        mask = self.weekday_mask
        if weekdays is not None:
            if (not isinstance(weekdays, list) or not weekdays
                or any(type(day) is not int or not 1 <= day <= 7 for day in weekdays)
                or len(set(weekdays)) != len(weekdays)):
                raise AppError("validation_error", "Weekdays must contain at least one unique ISO weekday (1–7).", 400)
            mask = sum(1 << (day - 1) for day in weekdays)
        start = self.start_minute if start_minute is None else start_minute
        end = self.end_minute if end_minute is None else end_minute
        if any(type(minute) is not int or not 0 <= minute <= 1439 for minute in (start, end)):
            raise AppError("validation_error", "Automation time window minutes must be between 0 and 1439.", 400)
        return ScheduleWindow(mask, start, end)

    def allows(self, local: datetime) -> bool:
        if not self.weekday_mask & (1 << local.weekday()):
            return False
        minute = local.hour * 60 + local.minute
        if self.start_minute <= self.end_minute:
            return self.start_minute <= minute <= self.end_minute
        return minute >= self.start_minute or minute <= self.end_minute

    def next_opening(self, local: datetime) -> datetime | None:
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
        openings = (self.start_minute,) if self.start_minute <= self.end_minute else (0, self.start_minute)
        for day in range(8):
            for minute in openings:
                opening = midnight + timedelta(days=day, minutes=minute)
                absolute = opening.astimezone(timezone.utc)
                normalized = absolute.astimezone()
                if absolute > local and normalized.date() == opening.date() and self.allows(normalized):
                    return absolute
        return None


def _next_run_at(
    schedule_kind: str, schedule_value: int, now: str | None = None,
    window: ScheduleWindow = ScheduleWindow(), *, interval_due: bool = False,
) -> str | None:
    base = _parse_utc(now or utc_now())
    kind, value = _validated_schedule(schedule_kind, schedule_value)
    if kind == "interval_minutes":
        candidate = base if interval_due else base + timedelta(minutes=value)
        local = candidate.astimezone()
        result = candidate if window.allows(local) else window.next_opening(local)
    else:
        local_base = base.astimezone().replace(tzinfo=None)
        if kind == "hourly_minute":
            candidate = local_base.replace(minute=value, second=0, microsecond=0)
            step, limit = timedelta(hours=1), 24 * 8
        else:
            hour, minute = divmod(value, 60)
            candidate = local_base.replace(hour=hour, minute=minute, second=0, microsecond=0)
            step, limit = timedelta(days=1), 8
        result = None
        for _ in range(limit + 1):
            if candidate > local_base and window.allows(candidate):
                absolute = candidate.astimezone(timezone.utc)
                if absolute.astimezone().replace(tzinfo=None) == candidate and absolute > base:
                    result = absolute
                    break
            candidate += step
    if result is None:
        return None
    return result.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_utc(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(timezone.utc)
    return parsed.astimezone(timezone.utc)


def _short_error(exc: Exception) -> str:
    text = str(exc).strip() or exc.__class__.__name__
    return text[:500]


def _log_scheduler_error(event: str, exc: Exception, automation_id: str | None = None) -> None:
    payload = {
        "event": event,
        "automationId": automation_id,
        "error": _short_error(exc),
    }
    print(json.dumps(payload, ensure_ascii=False), file=sys.stderr, flush=True)
